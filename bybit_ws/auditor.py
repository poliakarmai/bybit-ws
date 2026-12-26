"""LLM-аудитор «туда ли идём» — тонкий интерпретатор поверх детерминированных проверок.

Поломки детектирует `watchdog.py` (0 авто-входов при блокировках, протухший health).
Аудитор ничего не детектирует сам: раз в час он собирает снимок состояния, сверяет
его стабильные поля с прошлым прогоном и — только если что-то поменялось — спрашивает
модель, штатная ли это картина. **Торговых действий нет:** RPC читается только через
GET-роуты, SQLite открывается `mode=ro`, пишется единственное — JSONL-журнал.

Запуск:
    python3 -m bybit_ws.auditor                    # прогон (крон, ежечасно)
    python3 -m bybit_ws.auditor --dry-run --json   # только снимок, без модели
    python3 -m bybit_ws.auditor --check-heartbeat --max-age-min 90

Крон (Hermes, `no_agent`) доставляет stdout verbatim, поэтому аудитор сам никуда не
отправляет: алерт (watch/drift) — это просто текст в stdout. Пустой stdout = молчать.

Снимок делится на два списка полей:
  STABLE  — то, что входит в хеш: health-код, число позиций/ордеров, символы позиций,
            топ-3 нормализованных причин блокировок, equity-бакет, отпечаток риск-конфига.
  CONTEXT — не входит в хеш, идёт только в промпт: возраст цикла, число сигналов,
            последние 5 закрытых сделок, сырой equity.

Exit-коды: 0 ok/skip/алерт · 2 аргументы · 3 RPC/БД/модель недоступны ·
4 невалидный ответ модели · 5 протухший хартбит.

Почему `--dry-run` не пишет JSONL: диагностический прогон не должен выглядеть в
журнале как «аудитор работал» — иначе упавший крон маскируется ручной проверкой.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import constants
from .state_db import DB_PATH as DEFAULT_DB_PATH
from .watchdog import BLOCK_RE, SKIP_MARKERS, TS_RE, tail_lines

AUDITOR_DIRNAME = "auditor"
STATE_FILENAME = "last.json"
LOCK_FILENAME = ".lock"
TAIL_BYTES = 200_000  # events.log: хвост не больше 200 КБ
COOLDOWN_HOURS = 6
# Общий лимит на канал: даже при меняющейся ситуации не больше одного алерта
# за окно. Telegram — единственный живой канал (ntfy выжран по дневной квоте).
GLOBAL_COOLDOWN_HOURS = 3
DEFAULT_SINCE_HOURS = 6
DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_KEY_ENV = "OPENAI_API_KEY"
VALID_VERDICTS = ("ok", "watch", "drift")
ALERT_VERDICTS = ("watch", "drift")
SUMMARY_MAX = 300
MODEL_TIMEOUT = 60.0
# Таймаут одного GET к локальному RPC. `/balance` внутри ходит на биржу с
# REQUEST_TIMEOUT=15 и тремя ретраями: 4×15 с + бэкофф 1+3+5 = 69 с. Прежние
# 10 с рвали здоровый RPC (ReadTimeout в кроне 16.12 и 26.12), пока тот ждал биржу.
RPC_TIMEOUT = 75.0
MODEL_MAX_TOKENS = 1000
STALE_HEARTBEAT_MIN = 90

SYSTEM_PROMPT = """Ты аудитор торгового монитора bybit-ws. Тебе дают снимок состояния бота.
Правила:
1. Никаких торговых рекомендаций: не советуй входы, выходы, плечо, размер позиции.
2. Не выдумывай чисел. Каждое утверждение подкрепляй полем снимка.
3. Мало данных для вывода — verdict="watch", suspected=["мало данных"].
4. Нет входов при `filtered_entries.n > 0` — это НЕ простой бота: смотри `top_reasons`,
   назови, какие фильтры отсёкли кандидатов и сколько. `filtered_entries: null` значит
   «данных нет», а не «блокировок не было».
5. `positions: 0` при `trades_summary.n = 0` — за окно просто не было сделок; не делай
   выводов о торговле по пустому окну.
Ответ — строго JSON без markdown и без пояснений:
{"verdict":"ok|watch|drift","summary":"<=300 символов","evidence":["<поле>: <значение>"],"suspected":["..."]}
verdict: ok — картина штатная; watch — подозрительно, нужен человек; drift — ушли от цели."""

_NUM_RE = re.compile(r"[-+]?\d+(?:[.,]\d+)?")
_WS_RE = re.compile(r"\s+")
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class SnapshotError(Exception):
    """RPC или БД недоступны — снимок собрать нельзя (exit 3)."""


class ModelInvalid(Exception):
    """Модель вернула не JSON, пустой content или verdict вне множества (exit 4)."""


class ModelTruncated(ModelInvalid):
    """Ответ оборван по max_tokens (finish_reason=length) — лечится поднятием бюджета."""


class ModelTransportError(Exception):
    """Транспортный сбой вызова модели; retryable=True — имеет смысл один ретрай."""

    def __init__(self, msg: str, retryable: bool = True):
        super().__init__(msg)
        self.retryable = retryable


# ── нормализация и снимок ────────────────────────────────────────────────────

def normalize_reason(msg: str) -> str:
    """Причина блокировки без цифр и цен: регистр, пробелы и числа не меняют хеш."""
    s = _NUM_RE.sub(" ", msg.lower())
    return _WS_RE.sub(" ", s).strip()[:120]


def equity_bucket(value: float | None) -> float | None:
    """Equity до одной значащей цифры: 500.86 → 500.0, 1234.5 → 1000.0."""
    if value is None:
        return None
    if not value:
        return 0.0
    digits = math.floor(math.log10(abs(value)))
    step = 10 ** digits
    return float(round(value / step) * step)


def health_code(health: dict) -> str:
    """Компактный код здоровья: `alive` + наличие `last_cycle`."""
    alive = "alive" if health.get("alive") else "stale"
    cycle = "cycle" if health.get("last_cycle") else "nocycle"
    return f"{alive}_{cycle}"


def _as_list(data: object) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        # /positions в старых сборках отдавал dict символ → позиция
        return [dict(v, symbol=v.get("symbol", k)) if isinstance(v, dict) else {"symbol": k}
                for k, v in data.items()]
    return []


def _rpc(rpc_get, path: str) -> object:
    try:
        return rpc_get(path)
    except SnapshotError:
        raise
    except Exception as e:  # RPC не поднят / оборвался — штатный отказ
        raise SnapshotError(f"{path}: {type(e).__name__}: {e}") from e


def risk_fingerprint(cfg: dict) -> dict:
    """Отпечаток риск-конфига из `/config`: плечо и лимит позиций (ветка LONG)."""
    strategy: dict = cfg.get("strategy") or {}
    long_cfg: dict = strategy.get("long") or {}
    short_cfg: dict = strategy.get("short") or {}
    risk_cfg: dict = cfg.get("risk") or {}

    leverage = long_cfg.get("leverage", short_cfg.get("leverage"))
    max_positions = long_cfg.get("max_positions", short_cfg.get("max_positions"))
    if max_positions is None:
        max_positions = risk_cfg.get("max_long_positions")
    return {"leverage": leverage, "max_positions": max_positions}


def scan_blocks(lines: list[str], since: datetime) -> Counter:
    """Блокирующие строки окна, сгруппированные по нормализованной причине.

    Словарь блокировок (`BLOCK_RE`/`SKIP_MARKERS`) намеренно берётся из watchdog:
    аудитор не должен расходиться с детектором в том, что считать блокировкой.
    """
    reasons: Counter = Counter()
    for line in lines:
        mt = TS_RE.match(line)
        if not mt:
            continue
        try:
            ts = datetime.strptime(mt.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
        except ValueError:
            continue
        if ts < since:
            continue
        msg = line[mt.end():].strip()
        if any(s in msg for s in SKIP_MARKERS) or not BLOCK_RE.search(msg):
            continue
        reasons[normalize_reason(msg)] += 1
    return reasons


def recent_trades(db_path: str, limit: int = 5, since=None) -> list[dict]:
    """Последние закрытые сделки окна (SQLite строго read-only).

    `since` — aware `datetime` или epoch-секунды: при переданном `since` в выборку
    попадают только сделки с `closed_at >= since` (колонка — epoch-секунды).
    `since=None` — без фильтра по возрасту. Свежих сделок нет — пустой список.
    """
    path = Path(db_path)
    if not path.exists():
        raise SnapshotError(f"db not found: {path}")
    since_ts = since.timestamp() if isinstance(since, datetime) else since
    sql = ("SELECT closed_at, side, pnl, exit_reason FROM trade_history"
           " WHERE closed_at IS NOT NULL")
    params: list = []
    if since_ts is not None:
        sql += " AND closed_at >= ?"
        params.append(since_ts)
    sql += " ORDER BY closed_at DESC LIMIT ?"
    params.append(limit)
    uri = f"file:{path}?mode=ro"
    con = None
    try:
        con = sqlite3.connect(uri, uri=True, timeout=5.0)
        con.execute("PRAGMA busy_timeout=5000")
        rows = con.execute(sql, params).fetchall()
    except sqlite3.Error as e:
        raise SnapshotError(f"db read failed: {type(e).__name__}: {e}") from e
    finally:
        if con is not None:
            con.close()

    out = []
    for closed_at, side, pnl, exit_reason in rows:
        try:
            ts = datetime.fromtimestamp(int(closed_at), UTC).strftime("%Y-%m-%d %H:%M:%SZ")
        except (TypeError, ValueError, OSError):
            ts = str(closed_at)
        out.append({
            # В trade_history side — сторона ЗАКРЫВАЮЩЕГО ордера (Buy закрывает SHORT).
            "closed_at": ts,
            "closing_side": side,
            "pnl": round(float(pnl), 2) if pnl is not None else None,
            "exit_reason": exit_reason,
        })
    return out


def summarize_trades(trades: list[dict]) -> dict:
    """Агрегат по отобранным сделкам: трейлинг-стоп отдельно от убыточного SL.

    `sl_negative` — `exit_reason == 'SL'` и `pnl < 0`; `sl_positive` — `exit_reason == 'SL'`
    и `pnl > 0` (трейлинг-стоп); `pnl_sum` — сумма `pnl` по всем сделкам, 2 знака.
    Пустой вход — все нули.
    """
    sl_negative = 0
    sl_positive = 0
    pnl_sum = 0.0
    for trade in trades:
        pnl = trade.get("pnl")
        if pnl is not None:
            pnl_sum += float(pnl)
        if trade.get("exit_reason") != "SL" or pnl is None:
            continue
        if pnl < 0:
            sl_negative += 1
        elif pnl > 0:
            sl_positive += 1
    return {
        "n": len(trades),
        "sl_negative": sl_negative,
        "sl_positive": sl_positive,
        "pnl_sum": round(pnl_sum, 2),
    }


def counterfactual_summary(db_path: str, since=None, top_reasons: int = 3) -> dict | None:
    """Агрегат по отфильтрованным кандидатам (`counterfactual_entries`).

    Зачем: когда входов нет, модель видит `positions: 0` / `signals: 0` и пишет
    «бот простаивает», хотя причина — фильтры (imbalance, volume, MTF). Таблица
    копит ровно тех кандидатов, которых отсекли, поэтому по ней видно, ЧТО
    режет входы и сколько.

    Возвращает `None`, если таблицы нет (старая БД): пустой агрегат читался бы
    как «блокировок не было», а это ложь в другую сторону.

    Args:
        db_path: путь к state.db (открывается строго read-only).
        since: aware `datetime` или epoch — окно по `ts`.
        top_reasons: сколько самых частых причин вернуть.
    """
    path = Path(db_path)
    if not path.exists():
        return None
    since_ts = since.timestamp() if isinstance(since, datetime) else since
    sql = ("SELECT side, issues FROM counterfactual_entries"
           " WHERE ts IS NOT NULL")
    params: list = []
    if since_ts is not None:
        sql += " AND ts >= ?"
        params.append(since_ts)
    con = None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        con.execute("PRAGMA busy_timeout=5000")
        rows = con.execute(sql, params).fetchall()
    except sqlite3.Error:
        # Нет таблицы — признак «данных нет», а не «блокировок нет».
        return None
    finally:
        if con is not None:
            con.close()

    by_side: dict = {"Buy": 0, "Sell": 0}
    reasons: Counter = Counter()
    for side, issues in rows:
        # В таблице встречается и 'Buy', и 'BUY' — регистр не должен терять строки.
        key = "Sell" if str(side).strip().lower() == "sell" else "Buy"
        by_side[key] += 1
        # Причина без цифр: иначе каждая цена даёт свой ключ.
        reasons[normalize_reason(issues or "")] += 1

    return {
        "n": len(rows),
        "by_side": by_side,
        "top_reasons": [{"reason": r, "count": c}
                        for r, c in reasons.most_common(top_reasons)],
    }


def build_snapshot(rpc_get, db_path=None, log_path=None, now=None,
                   since_hours: int = DEFAULT_SINCE_HOURS) -> dict:
    """Снимок состояния: STABLE (в хеш) + CONTEXT (только в промпт)."""
    now = now or datetime.now(UTC)
    db_path = db_path or DEFAULT_DB_PATH
    log_path = log_path or constants.EVENTS_LOG
    since = now - timedelta(hours=since_hours)

    health = _rpc(rpc_get, "/health")
    if not isinstance(health, dict):
        raise SnapshotError("/health: unexpected payload")

    positions = _as_list(_rpc(rpc_get, "/positions"))
    orders = _as_list(_rpc(rpc_get, "/orders"))

    balance = _rpc(rpc_get, "/balance")
    if not isinstance(balance, dict):
        raise SnapshotError("/balance: unexpected payload")
    equity_raw = balance.get("equity")
    try:
        equity_raw = float(equity_raw) if equity_raw is not None else None
    except (TypeError, ValueError):
        equity_raw = None

    cfg = _rpc(rpc_get, "/config")
    if not isinstance(cfg, dict):
        raise SnapshotError("/config: unexpected payload")

    signals = _rpc(rpc_get, "/signals")
    n_signals = 0
    if isinstance(signals, dict):
        n_signals = len(_as_list(signals.get("long"))) + len(_as_list(signals.get("short")))

    symbols = sorted({str(p.get("symbol")) for p in positions if p.get("symbol")})
    top_blocks = [{"reason": r, "count": c}
                  for r, c in scan_blocks(tail_lines(Path(log_path), TAIL_BYTES), since).most_common(3)]

    last_cycle = health.get("last_cycle")
    try:
        cycle_age = int(max(0.0, now.timestamp() - float(last_cycle))) if last_cycle else None
    except (TypeError, ValueError):
        cycle_age = None

    stable = {
        "health": health_code(health),
        "positions": len(positions),
        "orders": len(orders),
        "symbols": symbols,
        # Только причины, без счётчиков: бот пишет одну и ту же блокировку
        # каждый цикл, и count рос бы 208 → 224 → … , меняя хеш ежечасно и
        # вызывая модель (и новый алерт) без изменения ситуации.
        "top_blocks": [b["reason"] for b in top_blocks],
        "equity_bucket": equity_bucket(equity_raw),
        "risk": risk_fingerprint(cfg),
    }
    recent = recent_trades(db_path, since=since.timestamp())
    context = {
        "cycle_age_sec": cycle_age,
        "signals": n_signals,
        "recent_trades": recent,
        "trades_window_hours": since_hours,
        "trades_summary": summarize_trades(recent),
        "equity": equity_raw,
        "block_counts": top_blocks,
        # Почему нет входов: агрегат по отсечённым фильтрами кандидатам.
        # Только контекст — в STABLE он бы менялся каждый час и звал модель.
        "filtered_entries": counterfactual_summary(db_path, since=since),
    }
    return {"stable": stable, "context": context}


def snapshot_hash(stable: dict) -> str:
    """sha256 канонического JSON стабильных полей."""
    blob = json.dumps(stable, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def prompt_payload(snapshot: dict) -> dict:
    """Снимок для модели. Сырой equity не отдаётся — только бакет из STABLE."""
    ctx = {k: v for k, v in snapshot["context"].items() if k != "equity"}
    return {"state": snapshot["stable"], **ctx}


# ── вызов модели ─────────────────────────────────────────────────────────────

def _http_post(url: str, headers: dict, body: dict, timeout: float) -> dict:
    """Реальный POST (единственное место, где нужен httpx)."""
    import httpx

    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, headers=headers, json=body)
    except httpx.TimeoutException as e:
        raise ModelTransportError(f"timeout: {e}", retryable=True) from e
    except httpx.HTTPError as e:
        raise ModelTransportError(f"transport: {type(e).__name__}: {e}", retryable=True) from e

    if resp.status_code >= 500:
        raise ModelTransportError(f"http {resp.status_code}", retryable=True)
    if resp.status_code >= 400:
        raise ModelTransportError(f"http {resp.status_code}", retryable=False)
    try:
        return resp.json()
    except ValueError as e:
        raise ModelInvalid(f"non-json response: {e}") from e


def _content_of(resp: dict) -> str:
    try:
        choice = resp["choices"][0]
        content = choice["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise ModelInvalid(f"unexpected response shape: {type(e).__name__}") from e
    # finish_reason == 'length' — ответ оборвался на середине JSON по max_tokens;
    # без этой проверки ошибка выглядит как «модель вернула мусор», хотя причина —
    # размер лимита (live 22.12: 400 токенов ↔ 1100 символов JSON).
    if isinstance(choice, dict) and choice.get("finish_reason") == "length":
        raise ModelTruncated("truncated by max_tokens (finish_reason=length)")
    if not isinstance(content, str) or not content.strip():
        raise ModelInvalid("empty content")
    return content.strip()


def parse_verdict(content: str) -> dict:
    """Разбор ответа модели. Строгий: verdict вне множества = невалидный вывод."""
    text = _FENCE_RE.sub("", content).strip()
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ModelInvalid(f"invalid json: {e}") from e
    if not isinstance(data, dict):
        raise ModelInvalid("verdict is not an object")
    verdict = data.get("verdict")
    if verdict not in VALID_VERDICTS:
        raise ModelInvalid(f"bad verdict: {verdict!r}")
    summary = str(data.get("summary") or "")[:SUMMARY_MAX]
    return {
        "verdict": verdict,
        "summary": summary,
        "evidence": [str(e) for e in _as_list(data.get("evidence"))][:10],
        "suspected": [str(s) for s in _as_list(data.get("suspected"))][:10],
    }


def call_model(snapshot, http_post=None, *, base_url=None, model=None,
               api_key=None, timeout: float = MODEL_TIMEOUT) -> dict:
    """Один POST в chat/completions. Ретрай ровно один — на timeout/5xx."""
    post = http_post or _http_post
    base = (base_url or os.environ.get("AUDITOR_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    model_name = model or os.environ.get("AUDITOR_MODEL") or DEFAULT_MODEL
    key_env = os.environ.get("AUDITOR_KEY_ENV") or DEFAULT_KEY_ENV
    if api_key is None:
        api_key = os.environ.get(key_env, "")

    url = f"{base}/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    budget = MODEL_MAX_TOKENS
    body = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(prompt_payload(snapshot),
                                                   ensure_ascii=False, indent=2)},
        ],
        "temperature": 0,
        "max_tokens": budget,
    }

    for attempt in (1, 2):
        try:
            resp = post(url, headers, body, timeout)
        except ModelInvalid:
            raise
        except ModelTransportError as e:
            if attempt == 1 and e.retryable:
                continue
            raise
        except Exception as e:  # неизвестный сбой транспорта — тоже ретраим один раз
            if attempt == 1:
                continue
            raise ModelTransportError(f"{type(e).__name__}: {e}") from e
        try:
            return parse_verdict(_content_of(resp))
        except ModelTruncated:
            # Обрезало по лимиту: один ретрай с удвоенным бюджетом (400 → 800 → …).
            # Живой кейс 22.12: снимок с 180 отсечёнными кандидатами дал 1100
            # символов JSON при max_tokens 400 и валил крон exit 4 каждый час.
            if attempt == 1:
                budget *= 2
                body = {**body, "max_tokens": budget}
                continue
            raise
    raise ModelTransportError("model unavailable")  # pragma: no cover


# ── состояние, журнал, лок ───────────────────────────────────────────────────

def auditor_dir(base: str | None = None) -> Path:
    """Каталог журнала аудитора: `base` или `DATA_DIR/auditor`, всегда создан.

    Возвращает `Path` и делает `mkdir(parents=True, exist_ok=True)`, то есть
    создаёт каталог, если его ещё нет. `OSError` (read-only ФС, права) здесь не
    перехватывается: вызывающий сам решает, что это «снимок не собран».
    """
    path = Path(base) if base else Path(constants.DATA_DIR) / AUDITOR_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_state(path: Path) -> dict:
    """Прочитать JSON-состояние прошлого прогона (`last.json`).

    Возвращает `dict`; при `OSError` (файла нет) или `ValueError` (битый JSON),
    а также если в файле лежит не объект, возвращает пустой `dict` — то есть
    «прогонов ещё не было». Ничего не пишет и файл не создаёт.
    """
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict) -> None:
    """Атомарная запись: временный файл рядом + os.replace."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w") as f:
        json.dump(state, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def append_jsonl(path: Path, record: dict) -> None:
    """Дописать одну запись в дневной JSONL-журнал (append-режим, UTF-8).

    Сериализует `record` через `json.dumps(..., ensure_ascii=False)` и пишет
    одной строкой с завершающим переводом строки; возвращает `None`. Файл не
    блокируется и не перечитывается, ошибки ввода-вывода не перехватываются.
    """
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with open(path, "a") as f:
        f.write(line)


def jsonl_path(directory: Path, now: datetime) -> Path:
    """Путь дневного журнала вида `<directory>/<YYYY-MM-DD>.jsonl`.

    Чистая функция без побочных эффектов: путь не создаётся и не проверяется,
    дата берётся из переданного `now`, а не из системных часов.
    """
    return directory / f"{now.strftime('%Y-%m-%d')}.jsonl"


def alert_key(verdict: str, digest: str) -> str:
    """Ключ дедупа — от вердикта и хеша СТАБИЛЬНОЙ части снимка.

    Формулировки модели плавают между прогонами («208 блокировок» / «224
    срабатывания блокировки»), поэтому дедуп по свободному тексту давал бы
    новый ключ каждый час. Ситуация та же → хеш тот же → алерт молчит.
    """
    blob = f"{verdict}|{digest}"
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


def _in_cooldown(state: dict, key: str, now_ts: float) -> bool:
    stale = now_ts - COOLDOWN_HOURS * 3600
    alerts = {k: v for k, v in (state.get("alerts") or {}).items()
              if isinstance(v, (int, float)) and v > stale}
    state["alerts"] = alerts
    return key in alerts


def format_alert(result: dict) -> str:
    """Собрать текст алерта для stdout из разобранного ответа модели.

    Возвращает `str` из строк, склеенных переводом строки: заголовок
    `🧭 аудитор bybit-ws: <ВЕРДИКТ ЗАГЛАВНЫМИ>`, затем `summary` (или
    `(без сводки)`), затем необязательный блок `evidence:` со строками
    `  - <пункт>` и необязательную строку `suspected: a; b`. Ключи `verdict`
    и `summary` обязательны (`KeyError` при отсутствии), сама функция ничего
    не печатает и не пишет.
    """
    lines = [f"🧭 аудитор bybit-ws: {result['verdict'].upper()}", result["summary"] or "(без сводки)"]
    if result.get("evidence"):
        lines.append("evidence:")
        lines.extend(f"  - {e}" for e in result["evidence"])
    if result.get("suspected"):
        lines.append("suspected: " + "; ".join(result["suspected"]))
    return "\n".join(lines)


def check_heartbeat(base_dir: str | None, max_age_min: int, now: datetime | None = None) -> int:
    """exit 5 и сообщение, если журнал пуст или последняя запись старше max_age_min."""
    now = now or datetime.now(UTC)
    directory = Path(base_dir) if base_dir else Path(constants.DATA_DIR) / AUDITOR_DIRNAME
    last_ts: float | None = None
    last_err: str | None = None
    for path in sorted(directory.glob("*.jsonl")) if directory.exists() else []:
        try:
            with open(path) as f:
                lines = [ln for ln in f.read().splitlines() if ln.strip()]
        except OSError as e:
            last_err = f"{path.name}: {e}"
            continue
        if not lines:
            continue
        try:
            ts_raw = datetime.fromisoformat(json.loads(lines[-1])["ts"])
        except (ValueError, KeyError, TypeError) as e:
            last_err = f"{path.name}: {type(e).__name__}"
            continue
        stamp = ts_raw.timestamp()
        if last_ts is None or stamp > last_ts:
            last_ts = stamp

    if last_ts is None:
        print(f"❌ аудитор: журнала нет в {directory}" + (f" ({last_err})" if last_err else ""))
        return 5
    age_min = (now.timestamp() - last_ts) / 60
    if age_min > max_age_min:
        print(f"❌ аудитор: хартбит протух — последняя запись {int(age_min)} мин назад "
              f"(порог {max_age_min} мин)")
        return 5
    return 0  # свежий хартбит — молчим


def acquire_lock(path: Path):
    """flock non-blocking; занято → None (второй прогон не должен ждать)."""
    # flock держится на открытом дескрипторе: закрыть его в context manager
    # значит отпустить блокировку до конца прогона.
    fh = open(path, "a+")  # noqa: SIM115
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


class _Args(argparse.Namespace):
    pass


def build_parser() -> argparse.ArgumentParser:
    """Собрать CLI-парсер аудитора, ничего при этом не разбирая.

    Регистрирует флаг `--dry-run` (печатать снимок, модель не звать, состояние
    не писать), `--json`, `--force` (звать модель даже при совпадении хеша),
    `--since-hours`, `--check-heartbeat` и `--max-age-min`. Возвращает готовый
    `argparse.ArgumentParser` с `prog="python3 -m bybit_ws.auditor"` и заданными
    значениями по умолчанию из констант модуля.
    """
    p = argparse.ArgumentParser(
        prog="python3 -m bybit_ws.auditor",
        description="LLM-аудитор bybit-ws: «туда ли идём» (только чтение и JSONL-журнал)",
    )
    p.add_argument("--dry-run", action="store_true",
                   help="печатать снимок, модель не звать, состояние не писать")
    p.add_argument("--json", action="store_true", help="JSON-вывод")
    p.add_argument("--force", action="store_true",
                   help="звать модель даже при совпадении хеша")
    p.add_argument("--since-hours", type=int, default=DEFAULT_SINCE_HOURS,
                   help=f"окно причин блокировок, часов (по умолчанию {DEFAULT_SINCE_HOURS})")
    p.add_argument("--check-heartbeat", action="store_true",
                   help="только проверить свежесть журнала")
    p.add_argument("--max-age-min", type=int, default=STALE_HEARTBEAT_MIN,
                   help=f"порог протухания хартбита, минут (по умолчанию {STALE_HEARTBEAT_MIN})")
    return p


def run_audit(argv=None, *, rpc_get=None, http_post=None, audit_base=None,
              db_path=None, log_path=None, now=None) -> int:
    """Один прогон аудитора. Все внешние зависимости — аргументами (для тестов)."""
    args = build_parser().parse_args(argv)
    now = now or datetime.now(UTC)

    if args.check_heartbeat:
        return check_heartbeat(audit_base, args.max_age_min, now)

    try:
        directory = auditor_dir(audit_base)
        journal = jsonl_path(directory, now)
    except OSError as e:
        # Каталог журнала недоступен (read-only ФС, права) — это не «ok»: молчать
        # нельзя, иначе упавший аудитор неотличим от здорового.
        print(f"❌ аудитор: каталог журнала недоступен — {e}", file=sys.stderr)
        return 3

    if not args.dry_run:
        lock = acquire_lock(directory / LOCK_FILENAME)
        if lock is None:
            append_jsonl(journal, {"ts": now.isoformat(), "verdict": "skipped_locked"})
            if args.json:
                print(json.dumps({"verdict": "skipped_locked"}, ensure_ascii=False))
            return 0
    else:
        lock = None

    try:
        try:
            snapshot = build_snapshot(rpc_get, db_path=db_path, log_path=log_path,
                                      now=now, since_hours=args.since_hours)
        except SnapshotError as e:
            if not args.dry_run:
                append_jsonl(journal, {"ts": now.isoformat(), "error": "snapshot_failed",
                                       "detail": str(e)[:200]})
            print(json.dumps({"error": "snapshot_failed", "detail": str(e)},
                             ensure_ascii=False) if args.json else
                  f"❌ аудитор: снимок не собран — {e}")
            return 3

        digest = snapshot_hash(snapshot["stable"])

        if args.dry_run:
            out = {"hash": digest, **snapshot}
            if args.json:
                print(json.dumps(out, ensure_ascii=False, indent=2))
            else:
                print(json.dumps(out, ensure_ascii=False))
            return 0

        state_path = directory / STATE_FILENAME
        state = load_state(state_path)
        if not args.force and state.get("hash") == digest:
            append_jsonl(journal, {"ts": now.isoformat(), "verdict": "skipped_same_hash",
                                   "hash": digest})
            if args.json:
                print(json.dumps({"verdict": "skipped_same_hash", "hash": digest},
                                 ensure_ascii=False))
            return 0

        try:
            result = call_model(snapshot, http_post)
        except ModelInvalid as e:
            append_jsonl(journal, {"ts": now.isoformat(), "error": "invalid_model_output",
                                   "detail": str(e)[:200], "hash": digest})
            if args.json:
                print(json.dumps({"error": "invalid_model_output", "detail": str(e)},
                                 ensure_ascii=False))
            else:
                print(f"❌ аудитор: невалидный ответ модели — {e}", file=sys.stderr)
            return 4
        except ModelTransportError as e:
            append_jsonl(journal, {"ts": now.isoformat(), "error": "model_unavailable",
                                   "detail": str(e)[:200], "hash": digest})
            if args.json:
                print(json.dumps({"error": "model_unavailable", "detail": str(e)},
                                 ensure_ascii=False))
            else:
                print(f"❌ аудитор: модель недоступна — {e}", file=sys.stderr)
            return 3

        verdict = result["verdict"]
        record = {"ts": now.isoformat(), "verdict": verdict, "hash": digest,
                  "summary": result["summary"]}
        state["hash"] = digest
        alerted = False
        if verdict in ALERT_VERDICTS:
            key = alert_key(verdict, digest)
            recent_alert = state.get("last_alert_at")
            channel_busy = (isinstance(recent_alert, (int, float))
                            and now.timestamp() - recent_alert < GLOBAL_COOLDOWN_HOURS * 3600)
            if not channel_busy and not _in_cooldown(state, key, now.timestamp()):
                state.setdefault("alerts", {})[key] = now.timestamp()
                state["last_alert_at"] = now.timestamp()
                record["key"] = key
                alerted = True
            elif channel_busy:
                record["suppressed"] = "global_cooldown"
        state["updated_at"] = now.isoformat()
        save_state(state_path, state)
        append_jsonl(journal, record)

        if alerted:
            print(json.dumps(record, ensure_ascii=False) if args.json
                  else format_alert(result))
        elif args.json:
            print(json.dumps({"verdict": verdict, "hash": digest, "alert": False},
                             ensure_ascii=False))
        return 0
    finally:
        if lock is not None:
            lock.close()


def main(argv=None) -> int:
    """Точка входа cron-прогона: `run_audit` с живыми RPC-GET и HTTP-вызовом модели.

    Возвращает exit-код `run_audit` (0 ok/пропуск/алерт, 2 аргументы, 3 RPC/БД/
    модель недоступны, 4 невалидный ответ модели, 5 протухший хартбит). Печатает
    алерт или JSON в stdout и дописывает запись в дневной JSONL. Торговых действий
    нет: RPC вызывается только GET-роутами, SQLite открывается `mode=ro`.
    """
    return run_audit(argv, rpc_get=real_rpc_get, http_post=_http_post)


def real_rpc_get(path: str, *, timeout: float | None = None) -> dict:
    """GET read-only RPC (Bearer из kv_store). Только чтение, только роуты из списка.

    Таймаут по умолчанию `RPC_TIMEOUT`, а не 10 с: RPC сам ждёт биржу (до ~69 с на
    `/balance`), и короткий клиентский таймаут превращает нормальный ответ в фейл крона.
    """
    headers = {}
    token = _rpc_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    import httpx

    url = f"http://127.0.0.1:8766{path}"
    wait = RPC_TIMEOUT if timeout is None else timeout
    with httpx.Client(timeout=wait) as client:
        resp = client.get(url, headers=headers)
    if resp.status_code >= 400:
        raise SnapshotError(f"{path}: http {resp.status_code}")
    return resp.json()


def _rpc_token() -> str:
    """RPC-токен из state.db/kv_store (read-only), как это делают отчёты."""
    try:
        con = sqlite3.connect(f"file:{DEFAULT_DB_PATH}?mode=ro", uri=True, timeout=5.0)
        try:
            row = con.execute("SELECT value FROM kv_store WHERE key='rpc_auth_token'").fetchone()
        finally:
            con.close()
        return row[0] if row and row[0] else ""
    except sqlite3.Error:
        return ""


if __name__ == "__main__":
    raise SystemExit(main())