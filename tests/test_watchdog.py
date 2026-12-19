"""Тесты сторожа молчаливой блокировки входов (watchdog.py).

Сценарий-эталон: инцидент 31.10.2026 — 305 строк `💸 Депозит ... входы заблокированы`
и ноль авто-входов. Сторож обязан такое поймать и не звонить на обычную фильтрацию
кандидатов (`🚫 ... пропускаю`), которой в логе тысячи.
"""

import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from watchdog import build_report, reason_key, should_alert, tail_lines

NOW = datetime(2026, 10, 31, 9, 0, 0, tzinfo=UTC)
DEPOSIT = "💸 Депозит $-5.6 < $30.0 — входы заблокированы"
SKIP = "🚫 auto_short: SOLUSDT dry-spell throttle (12 холостых) — пропускаю"
POST_ONLY = "⛔ POST-ONLY LONG BTCUSDT: Order would immediately match — вход не открыт"


def _log(tmp_path: Path, lines: list[str]) -> Path:
    p = tmp_path / "events.log"
    p.write_text("\n".join(lines) + "\n")
    return p


def _db(tmp_path: Path, entries_at: list[datetime]) -> Path:
    p = tmp_path / "state.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE trade_history (id INTEGER PRIMARY KEY, entry_at INTEGER, manual INTEGER)")
    for ts in entries_at:
        con.execute("INSERT INTO trade_history (entry_at, manual) VALUES (?, 0)", (int(ts.timestamp()),))
    con.commit()
    con.close()
    return p


def _line(ts: datetime, msg: str) -> str:
    return f"[{ts.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"


def test_incident_31_10_alerts(tmp_path):
    """Депозитный гейт молотит, входов ноль → алерт."""
    lines = [_line(NOW - timedelta(minutes=m), DEPOSIT) for m in range(1, 40)]
    rep = build_report(6, 20, db_path=_db(tmp_path, []), log_path=_log(tmp_path, lines), now=NOW)
    assert rep["entries"] == 0 and rep["blocks"] == 39
    assert rep["alert"] is True
    assert "Депозит" in rep["top_reasons"][0]["reason"]


def test_entries_present_no_alert(tmp_path):
    """Один вход за окно — торговля живая, паники нет."""
    lines = [_line(NOW - timedelta(minutes=m), DEPOSIT) for m in range(1, 40)]
    rep = build_report(6, 20, db_path=_db(tmp_path, [NOW - timedelta(hours=2)]),
                       log_path=_log(tmp_path, lines), now=NOW)
    assert rep["entries"] == 1
    assert rep["alert"] is False


def test_candidate_filtering_is_not_a_block(tmp_path):
    """`пропускаю` — рабочая фильтрация, а не блокировка: 500 строк → тишина."""
    lines = [_line(NOW - timedelta(minutes=m), SKIP) for m in range(1, 500)]
    rep = build_report(6, 20, db_path=_db(tmp_path, []), log_path=_log(tmp_path, lines), now=NOW)
    assert rep["blocks"] == 0
    assert rep["alert"] is False


def test_below_threshold_and_old_lines(tmp_path):
    """Мало блокировок — не алерт; строки вне окна не считаются."""
    lines = [_line(NOW - timedelta(minutes=m), POST_ONLY) for m in range(1, 5)]
    lines += [_line(NOW - timedelta(hours=10), DEPOSIT)] * 50
    rep = build_report(6, 20, db_path=_db(tmp_path, []), log_path=_log(tmp_path, lines), now=NOW)
    assert rep["blocks"] == 4
    assert rep["alert"] is False


def test_reason_key_is_stable():
    a = reason_key("💸 Депозит $-5.6 < $30.0 — входы заблокированы")
    b = reason_key("💸 Депозит $-12.34 < $30.0 — входы заблокированы")
    assert a == b
    assert "SYM" in reason_key("⛔ POST-ONLY LONG SOLUSDT: отказ")


def test_tail_lines_limits_read(tmp_path):
    p = tmp_path / "big.log"
    p.write_text("\n".join(f"line {i}" for i in range(1000)) + "\n")
    got = tail_lines(p, max_bytes=200)
    assert len(got) < 1000 and got[-1] == "line 999"


def test_should_alert_rules():
    assert should_alert(0, 20, 20) is True
    assert should_alert(0, 19, 20) is False
    assert should_alert(1, 999, 20) is False


def test_report_keeps_real_amounts(tmp_path):
    """Нормализованный ключ («$N < $N») не должен скрывать фактические суммы.

    Группировка нужна, но в отчёте и алерте рядом с ключом идёт последний сырой
    текст: иначе «Депозит $N < $N» не отличить от «$-5.6 < $30» и диагноз
    «входы режет порог депозита» превращается в загадку.
    """
    from watchdog import format_alert

    lines = [_line(NOW - timedelta(minutes=m), DEPOSIT) for m in range(1, 5)]
    lines.append(_line(NOW - timedelta(minutes=1),
                       "💸 Депозит $11.6 < $30.0 — входы заблокированы"))
    rep = build_report(6, 4, db_path=_db(tmp_path, []), log_path=_log(tmp_path, lines), now=NOW)

    top = rep["top_reasons"][0]
    assert top["reason"] == "💸 Депозит $N < $N — входы заблокированы"
    assert "$11.6" in top["last"] and "$30.0" in top["last"]
    assert "$11.6" in format_alert(rep) and "$N" not in format_alert(rep)


# ── Устойчивость к троттлингу депозитного лога ──────────────────────────────
# После подавления спама «Депозит $N < $N» пишется ~раз в час вместо сотен раз
# за цикл. Порог «≥20 строк» тогда не набирается при ЖИВОМ сигнале, и сторож
# замолкает навсегда. Второй критерий — число РАЗНЫХ часов с блокировками.

def test_throttled_log_still_alerts_by_hours(tmp_path):
    """6 строк (по одной в час) при нуле входов → алерт по критерию часов."""
    lines = [_line(NOW - timedelta(hours=h), DEPOSIT) for h in range(1, 7)]
    rep = build_report(6, 20, db_path=_db(tmp_path, []), log_path=_log(tmp_path, lines), now=NOW)

    assert rep["blocks"] == 6
    assert rep["blocked_hours"] == 6
    assert rep["alert"] is True, "троттлинг не должен ослеплять сторожа"


def test_single_throttled_line_no_alert(tmp_path):
    """Одна строка в одном часу — не повод звонить (разовый случай, порог не набран)."""
    lines = [_line(NOW - timedelta(hours=1), DEPOSIT)]
    rep = build_report(6, 20, db_path=_db(tmp_path, []), log_path=_log(tmp_path, lines), now=NOW)

    assert rep["blocks"] == 1
    assert rep["blocked_hours"] == 1
    assert rep["alert"] is False


def test_many_lines_same_hour_counts_one_hour(tmp_path):
    """Сотня строк в одном часу = 1 час, но порог по строкам всё равно срабатывает."""
    lines = [_line(NOW - timedelta(minutes=m), DEPOSIT) for m in range(1, 40)]
    rep = build_report(6, 20, db_path=_db(tmp_path, []), log_path=_log(tmp_path, lines), now=NOW)

    assert rep["blocked_hours"] == 1
    assert rep["blocks"] == 39
    assert rep["alert"] is True, "старый критерий по количеству строк должен работать"


def test_should_alert_hours_criterion():
    """Прямой тест нового правила should_alert."""
    # входов нет, строк мало, но блокировки идут 3 разных часа → алерт
    assert should_alert(0, 3, 20, n_hours=3) is True
    # два часа — ниже порога
    assert should_alert(0, 2, 20, n_hours=2) is False
    # входы есть — тихо независимо от блокировок
    assert should_alert(1, 999, 20, n_hours=24) is False
    # старый путь без n_hours не ломается
    assert should_alert(0, 25, 20) is True
    assert should_alert(0, 25, 20, n_hours=0) is True


def test_main_is_silent_when_ok(tmp_path, monkeypatch, capsys):
    """Контракт с no_agent-кроном: stdout доставляется вербатим, поэтому при ``ok``
    печатать нечего. Регресс 19.12.2026 — крон ежечасно слал «входов 1 … ok».

    Негативный контроль внутри: тот же прогон с ``--verbose`` обязан печатать
    отчёт при ok, иначе тест зелёный и на «main вообще ничего не печатает».
    """
    import watchdog as wd

    lines = [_line(NOW - timedelta(minutes=5), POST_ONLY)]  # 1 блокировка, входов 0
    log = _log(tmp_path, lines)
    db = _db(tmp_path, [NOW - timedelta(minutes=30)])       # есть вход → ok
    monkeypatch.setattr(wd, "EVENTS_LOG_PATH", log)
    monkeypatch.setattr(wd, "STATE_DB_PATH", db)
    monkeypatch.setattr(wd, "datetime", _FrozenDatetime)

    assert wd.main(["--hours", "6"]) == 0
    assert capsys.readouterr().out == "", "при ok stdout обязан быть пустым (иначе крон спамит)"

    assert wd.main(["--hours", "6", "--verbose"]) == 0
    out = capsys.readouterr().out
    assert "ok" in out and "входов 1" in out, "негативный контроль: --verbose печатает отчёт при ok"

    assert wd.main(["--hours", "6", "--json"]) == 0
    assert '"alert": false' in capsys.readouterr().out


def test_main_prints_report_on_alert(tmp_path, monkeypatch, capsys):
    """Сработавший сторож обязан печатать отчёт (его доставляет крон) даже без --verbose."""
    import watchdog as wd

    lines = [_line(NOW - timedelta(minutes=m), DEPOSIT) for m in range(1, 40)]
    log = _log(tmp_path, lines)
    db = _db(tmp_path, [])                                  # входов ноль
    monkeypatch.setattr(wd, "EVENTS_LOG_PATH", log)
    monkeypatch.setattr(wd, "STATE_DB_PATH", db)
    monkeypatch.setattr(wd, "datetime", _FrozenDatetime)

    assert wd.main(["--hours", "6", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "ALERT" in out and "входов 0" in out, "при срабатывании отчёт печатается"


class _FrozenDatetime(datetime):
    """datetime.now() → NOW, чтобы фикстуры не зависели от реальных часов."""

    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.astimezone(tz)
