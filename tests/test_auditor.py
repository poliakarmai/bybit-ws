"""Тесты LLM-аудитора: без сети и без боевой БД.

Всё внешнее инжектируется аргументами: `rpc_get`, `http_post`, `audit_base`,
`db_path`, `log_path`, `now`. Модульные константы путей не патчатся — иначе тест
проверял бы monkeypatch, а не код.
"""

from __future__ import annotations

import copy
import fcntl
import json
import os
import sqlite3
import sys
from datetime import UTC, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root

import pytest

from bybit_ws import auditor

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
OK = {"verdict": "ok", "summary": "всё штатно", "evidence": ["positions: 0"], "suspected": []}
WATCH = {"verdict": "watch", "summary": "нет входов при блокировках",
         "evidence": ["top_blocks: 40"], "suspected": ["депозит ниже порога"]}
WATCH_OTHER = {"verdict": "watch", "summary": "просадка equity",
               "evidence": ["equity_bucket: 400.0"], "suspected": ["equity упала"]}

BASE_RPC = {
    "/health": {"alive": True, "last_cycle": NOW.timestamp() - 60},
    "/positions": [],
    "/orders": [],
    "/balance": {"equity": 500.86},
    "/config": {"strategy": {"long": {"leverage": 3, "max_positions": 5}}, "risk": {}},
    "/signals": {"long": [], "short": []},
}

POSITIONS = [
    {"symbol": "BTCUSDT", "side": "Buy"},
    {"symbol": "ETHUSDT", "side": "Sell"},
]


# ── fakes ────────────────────────────────────────────────────────────────────

class FakePost:
    """POST-заглушка: отдаёт содержимое по порядку, короткий список повторяет последний."""

    def __init__(self, *contents):
        self.contents = list(contents)
        self.calls: list[dict] = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append({"url": url, "headers": headers, "body": body, "timeout": timeout})
        item = self.contents[min(len(self.calls) - 1, len(self.contents) - 1)]
        if isinstance(item, Exception):
            raise item
        content = item if isinstance(item, str) else json.dumps(item)
        return {"choices": [{"message": {"content": content}}]}


def rpc_with(**overrides) -> object:
    """rpc_get по словарю; значение-исключение поднимается как сбой транспорта."""
    data = copy.deepcopy(BASE_RPC)
    data.update(overrides)

    def rpc_get(path):
        value = data[path]
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value)

    return rpc_get


# ── окружение ────────────────────────────────────────────────────────────────

def block_line(minutes_ago: int, msg: str) -> str:
    ts = (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")
    return f"[{ts}] {msg}"


BLOCK_MSG = "💸 Депозит $-5.6 < $30 — входы заблокированы"


@pytest.fixture
def env(tmp_path):
    """tmp_path в роли DATA_DIR: БД, events.log и каталог журнала внутри."""
    db_path = tmp_path / "state.db"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE trade_history ("
                "closed_at INTEGER, side TEXT, pnl REAL, exit_reason TEXT)")
    con.executemany(
        "INSERT INTO trade_history VALUES (?,?,?,?)",
        [(int((NOW - timedelta(hours=i)).timestamp()), "Sell", -1.5 * i, "SL") for i in range(1, 4)],
    )
    con.commit()
    con.close()

    (tmp_path / "events.log").write_text("\n".join([
        block_line(30, BLOCK_MSG),
        block_line(20, BLOCK_MSG),
        block_line(10, "🚫 auto_short: BTCUSDT dry-spell throttle (3 холостых) — пропускаю"),
    ]) + "\n")
    return tmp_path


def run(env, argv=None, rpc_get=None, post=None, now=None) -> int:
    return auditor.run_audit(
        argv if argv is not None else [],
        rpc_get=rpc_get or rpc_with(),
        http_post=post or FakePost(OK),
        audit_base=str(env / "auditor"),
        db_path=str(env / "state.db"),
        log_path=str(env / "events.log"),
        now=now or NOW,
    )


def journal(env, now=None) -> list[dict]:
    path = env / "auditor" / f"{(now or NOW).strftime('%Y-%m-%d')}.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# ── 1-2: хеш стабильных полей ────────────────────────────────────────────────

def test_same_stable_differs_context_skips_model(env, capsys):
    post = FakePost(OK)
    assert run(env, rpc_get=rpc_with(), post=post) == 0
    assert post.calls, "первый прогон обязан спросить модель"
    capsys.readouterr()

    later = NOW + timedelta(hours=1)
    changed_context = rpc_with(**{
        "/health": {"alive": True, "last_cycle": later.timestamp() - 7},
        "/balance": {"equity": 512.4},          # другой сырой equity, тот же бакет 500
        "/signals": {"long": [{"symbol": "BTCUSDT"}], "short": []},
    })
    assert run(env, rpc_get=changed_context, post=post, now=later) == 0

    assert len(post.calls) == 1, "CONTEXT не входит в хеш — модель звать не должны"
    assert capsys.readouterr().out == ""
    assert journal(env, later)[-1] == {"ts": later.isoformat(),
                                      "verdict": "skipped_same_hash",
                                      "hash": journal(env, later)[-1]["hash"]}


def test_positions_count_change_calls_model(env):
    post = FakePost(OK)
    assert run(env, rpc_get=rpc_with(), post=post) == 0
    assert run(env, rpc_get=rpc_with(**{"/positions": POSITIONS}),
               post=post, now=NOW + timedelta(hours=1)) == 0
    assert len(post.calls) == 2


# ── 3-6: вердикты и кулдаун ──────────────────────────────────────────────────

def test_ok_verdict_mute_with_record(env, capsys):
    post = FakePost(OK)
    assert run(env, rpc_get=rpc_with(), post=post) == 0
    assert capsys.readouterr().out == "", "ok не должен ничего печатать"
    assert journal(env)[-1]["verdict"] == "ok"


def test_watch_verdict_prints_once(env, capsys):
    assert run(env, rpc_get=rpc_with(), post=FakePost(WATCH)) == 0
    out = capsys.readouterr().out
    assert out.strip()
    assert out.count("🧭") == 1 and "WATCH" in out


def test_watch_repeat_in_cooldown_is_mute(env, capsys):
    assert run(env, rpc_get=rpc_with(), post=FakePost(WATCH)) == 0
    assert capsys.readouterr().out.strip()

    # STABLE поменялся (иначе был бы skipped_same_hash), suspected — тот же
    post = FakePost(WATCH)
    assert run(env, rpc_get=rpc_with(**{"/positions": POSITIONS}),
               post=post, now=NOW + timedelta(hours=1)) == 0
    assert post.calls, "хеш изменился — модель должна быть вызвана"
    assert capsys.readouterr().out == "", "кулдаун 6ч на тот же ключ"
    assert journal(env, NOW + timedelta(hours=1))[-1]["verdict"] == "watch"


def test_changed_situation_alerts_after_global_cooldown(env, capsys):
    assert run(env, rpc_get=rpc_with(), post=FakePost(WATCH)) == 0
    capsys.readouterr()

    later = NOW + timedelta(hours=4)  # общий кулдаун на канал — 3 ч
    assert run(env, rpc_get=rpc_with(**{"/positions": POSITIONS}),
               post=FakePost(WATCH_OTHER), now=later) == 0
    assert capsys.readouterr().out.count("🧭") == 1


def test_same_situation_30min_later_suppressed_by_channel_cooldown(env, capsys):
    assert run(env, rpc_get=rpc_with(), post=FakePost(WATCH)) == 0
    capsys.readouterr()

    later = NOW + timedelta(minutes=30)
    assert run(env, rpc_get=rpc_with(**{"/positions": POSITIONS}),
               post=FakePost(WATCH), now=later) == 0
    assert capsys.readouterr().out == ""
    assert journal(env, later)[-1].get("suppressed") == "global_cooldown"


def test_block_count_growth_does_not_change_hash(env):
    """Счётчик одной и той же блокировки растёт каждый цикл — это CONTEXT.

    Регресс с живого прогона: count входил в хеш, и аудитор звал модель
    (и слал новый алерт) ежечасно при неизменной ситуации.
    """
    post = FakePost(WATCH)
    assert run(env, rpc_get=rpc_with(), post=post) == 0
    capsys_out_calls = len(post.calls)

    log = env / "events.log"
    log.write_text(log.read_text() + "\n".join([
        block_line(5, BLOCK_MSG), block_line(4, BLOCK_MSG), block_line(3, BLOCK_MSG),
    ]) + "\n")

    assert run(env, rpc_get=rpc_with(), post=post, now=NOW + timedelta(hours=1)) == 0
    assert len(post.calls) == capsys_out_calls, "вырос только счётчик — модель не нужна"
    assert journal(env, NOW + timedelta(hours=1))[-1]["verdict"] == "skipped_same_hash"


# ── 7-9: невалидный вывод и недоступная модель ───────────────────────────────

def test_invalid_json_exit_4_no_alert(env, capsys):
    assert run(env, rpc_get=rpc_with(), post=FakePost("не json вовсе")) == 4
    captured = capsys.readouterr()
    assert captured.out == "", "невалидный вывод модели — не алерт"
    assert "невалидный ответ модели" in captured.err
    assert journal(env)[-1]["error"] == "invalid_model_output"


def test_verdict_outside_set_exit_4(env, capsys):
    assert run(env, rpc_get=rpc_with(),
               post=FakePost({"verdict": "panic", "summary": "x", "evidence": [], "suspected": []})) == 4
    captured = capsys.readouterr()
    assert captured.out == ""
    assert journal(env)[-1]["error"] == "invalid_model_output"


def test_model_timeout_retries_once_then_exit_3(env, capsys):
    post = FakePost(auditor.ModelTransportError("timeout", retryable=True))
    assert run(env, rpc_get=rpc_with(), post=post) == 3
    assert len(post.calls) == 2, "ровно один ретрай"
    assert capsys.readouterr().out == ""
    assert journal(env)[-1]["error"] == "model_unavailable"


class TruncatedPost:
    """POST, который отдаёт finish_reason=length: JSON оборвался на середине."""

    def __init__(self, *finish_reasons):
        self.reasons = list(finish_reasons)
        self.calls: list[dict] = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append({"body": body})
        reason = self.reasons[min(len(self.calls) - 1, len(self.reasons) - 1)]
        content = ('{"verdict":"ok","summary":"обор' if reason == "length"
                   else json.dumps(OK, ensure_ascii=False))
        return {"choices": [{"finish_reason": reason, "message": {"content": content}}]}


def test_truncated_by_max_tokens_retries_with_bigger_budget(env, capsys):
    """Обрыв по лимиту — не «мусор от модели»: один ретрай с удвоенным max_tokens."""
    post = TruncatedPost("length", "stop")
    assert run(env, rpc_get=rpc_with(), post=post) == 0
    assert len(post.calls) == 2, "ровно один ретрай на обрыв"
    assert post.calls[0]["body"]["max_tokens"] == auditor.MODEL_MAX_TOKENS
    assert post.calls[1]["body"]["max_tokens"] == auditor.MODEL_MAX_TOKENS * 2
    assert journal(env)[-1]["verdict"] == "ok"


def test_truncated_twice_exit_4_with_clear_reason(env, capsys):
    post = TruncatedPost("length")
    assert run(env, rpc_get=rpc_with(), post=post) == 4
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "finish_reason=length" in captured.err
    assert journal(env)[-1]["error"] == "invalid_model_output"
    assert "truncated by max_tokens" in journal(env)[-1]["detail"]


# ── 10-12: снимок, хартбит, лок ──────────────────────────────────────────────

def test_rpc_failure_exit_3_snapshot_failed(env, capsys):
    post = FakePost(OK)
    assert run(env, argv=["--json"],
               rpc_get=rpc_with(**{"/health": RuntimeError("connection refused")}),
               post=post) == 3
    out = capsys.readouterr().out
    assert json.loads(out)["error"] == "snapshot_failed"
    assert post.calls == [], "при неудачном снимке модель не зовём"
    assert journal(env)[-1]["error"] == "snapshot_failed"


def test_heartbeat_fresh_silent_stale_exit_5(env, capsys):
    hb = ["--check-heartbeat", "--max-age-min", "90"]

    assert run(env, argv=hb) == 5, "журнала нет — протухший хартбит"
    assert capsys.readouterr().out.strip()

    assert run(env, rpc_get=rpc_with(), post=FakePost(OK)) == 0
    capsys.readouterr()

    assert run(env, argv=hb) == 0
    assert capsys.readouterr().out == "", "свежий хартбит молчит"

    assert run(env, argv=hb, now=NOW + timedelta(hours=3)) == 5
    assert "протух" in capsys.readouterr().out


def test_lock_busy_skips(env, capsys):
    directory = env / "auditor"
    directory.mkdir(parents=True, exist_ok=True)
    holder = open(directory / ".lock", "a+")  # noqa: SIM115 — держим flock
    fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        post = FakePost(OK)
        assert run(env, rpc_get=rpc_with(), post=post) == 0
        assert capsys.readouterr().out == ""
        assert journal(env)[-1]["verdict"] == "skipped_locked"
        assert post.calls == []
    finally:
        fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
        holder.close()


def test_unwritable_journal_dir_exit_3(env, capsys):
    """Read-only ФС: молчать нельзя, но и трейсбека в крон быть не должно."""
    blocker = env / "not-a-dir"
    blocker.write_text("x")
    rc = auditor.run_audit([], rpc_get=rpc_with(), http_post=FakePost(OK),
                           audit_base=str(blocker / "auditor"),
                           db_path=str(env / "state.db"),
                           log_path=str(env / "events.log"), now=NOW)
    assert rc == 3
    captured = capsys.readouterr()
    assert captured.out == "" and "недоступен" in captured.err


# ── 13: нормализация причин блокировок ───────────────────────────────────────

def test_reason_normalization_keeps_hash_stable(env):
    noisy = env / "events_noisy.log"
    noisy.write_text("\n".join([
        block_line(30, "💸   ДЕПОЗИТ $-12.75 < $30 —    ВХОДЫ заблокированы"),
        block_line(20, "💸 Депозит $-5.6 < $30 — входы заблокированы"),
        block_line(10, "💸 депозит $-1000 < $50 — входы заблокированы"),
    ]) + "\n")

    plain = auditor.build_snapshot(rpc_with(), db_path=str(env / "state.db"),
                                   log_path=str(env / "events.log"), now=NOW)
    same = auditor.build_snapshot(rpc_with(), db_path=str(env / "state.db"),
                                  log_path=str(noisy), now=NOW)
    assert same["stable"]["top_blocks"][0] == plain["stable"]["top_blocks"][0]
    same["stable"]["top_blocks"] = plain["stable"]["top_blocks"]
    assert auditor.snapshot_hash(same["stable"]) == auditor.snapshot_hash(plain["stable"])

    other = env / "events_other.log"
    other.write_text(block_line(10, "🛑 STOP: маржа ниже лимита") + "\n")
    third = auditor.build_snapshot(rpc_with(), db_path=str(env / "state.db"),
                                   log_path=str(other), now=NOW)
    assert auditor.snapshot_hash(third["stable"]) != auditor.snapshot_hash(plain["stable"])

# ── 14: таймаут снимка обязан переживать ретраи RPC ──────────────────────────


def test_rpc_timeout_survives_balance_retries():
    """`/balance` ждёт биржу (4×15 с + бэкофф), клиентский таймаут должен быть выше.

    С 10 с (было) здоровый RPC рвался `ReadTimeout` в кроне — 16.12 и 26.12.
    """
    from bybit_ws import api

    worst_case = api.REQUEST_TIMEOUT * (api.MAX_RETRIES + 1) + sum(api.RETRY_DELAYS)
    assert auditor.RPC_TIMEOUT >= worst_case, (
        f"RPC_TIMEOUT {auditor.RPC_TIMEOUT} с < худшего случая {worst_case} с у /balance")


def test_real_rpc_get_uses_rpc_timeout(monkeypatch):
    """Дефолтный вызов проходит в httpx таймаут RPC_TIMEOUT, а не 10 с."""
    import types

    seen: dict = {}

    class FakeClient:
        def __init__(self, timeout):
            seen["timeout"] = timeout

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, headers=None):
            seen["url"] = url

            class R:
                status_code = 200

                @staticmethod
                def json():
                    return {"equity": 1.0}

            return R()

    fake = types.ModuleType("httpx")
    fake.Client = FakeClient
    monkeypatch.setitem(sys.modules, "httpx", fake)
    monkeypatch.setattr(auditor, "_rpc_token", lambda: "tok")

    assert auditor.real_rpc_get("/balance") == {"equity": 1.0}
    assert seen["timeout"] == auditor.RPC_TIMEOUT
    assert seen["url"].endswith("/balance")
    # явный аргумент по-прежнему переопределяет таймаут
    auditor.real_rpc_get("/health", timeout=2.5)
    assert seen["timeout"] == 2.5
