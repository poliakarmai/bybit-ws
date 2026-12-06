"""Детерминированный backtest-движок для дерева экспериментов.

Обёртка над строительными блоками bybit_ws.paper_trade (PaperExchange, calc_bb,
calc_atr, score_coin) с двумя ключевыми отличиями от боевого paper_trade.run_backtest:

  1. **Фиксированное окно данных.** paper_trade берёт end_ms = time.time(),
     поэтому два прогона «с одинаковыми inputs» дают разные данные. Здесь end_ms
     задаётся явно (--end-date или детерминированный floor «сейчас»), а свечи
     кэшируются на диск по ключу (symbol, interval, start_ms, end_ms).

  2. **Кэш свечей.** Второй прогон с теми же inputs читает кэшированный массив
     свечей — это гарантирует *байт-в-байт* идентичные метрики (критерий
     воспроизводимости из ТЗ), даже если сеть недоступна или Bybit отдал чуть
     иной срез.

Симуляция детерминирована: чистый Python, без random, без ML, без живых ордеров.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import subprocess
from bisect import bisect_left
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import mean, stdev
from typing import Any

# Пакет bybit_ws/__init__.py при импорте делает read-only GET (детект hedge-режима)
# и НЕ трогает state.db на запись. Это тот же read-путь, что и у paper_trade.
from bybit_ws.paper_trade import (
    DEFAULT_SL_PCT,
    MIN_SCORE,
    PaperExchange,
    calc_atr,
    calc_bb,
    score_coin,
)

REPO_ROOT = Path(__file__).resolve().parents[2]          # /home/openclaw/bybit-ws
DATA_DIR = Path.home() / ".local" / "share" / "bybit-ws" / "experiments"
KLINE_CACHE_DIR = DATA_DIR / "klines_cache"
RUNS_DIR = DATA_DIR / "runs"
STATE_DB_PATH = Path.home() / ".local" / "share" / "bybit-ws" / "state.db"

ENGINE_VERSION = "1.0"

# Параметры-дефолты (совпадают с боевыми paper_trade, чтобы baseline был сравним)
DEFAULT_PARAMS: dict[str, Any] = {
    "risk_pct": 5.0,
    "rr_ratio": 2.0,
    "sl_pct": DEFAULT_SL_PCT,
    "min_score": MIN_SCORE,
    "bb_period": 20,
    "bb_std_mult": 2.0,
}


# ── git / время ────────────────────────────────────────────────

def git_commit() -> str | None:
    """Текущий HEAD коммита репозитория (для run-манифеста)."""
    try:
        out = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL, timeout=5,
        )
        return out.decode().strip() or None
    except Exception:
        return None


CONFIG_PATH = Path.home() / ".config" / "bybit-ws" / "config.yaml"


def config_hash(path: Path | None = None) -> str | None:
    """SHA-256 боевого config.yaml — на каком конфиге жил бот в момент прогона.

    None, если файла нет (CI/чистый клон): прогон всё равно валиден, но в
    манифесте видно, что снимок конфига отсутствует.
    """
    p = Path(path or CONFIG_PATH)
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return None


def params_hash(params: dict) -> str:
    """SHA-256 канонизированных параметров прогона (порядок ключей не важен)."""
    blob = json.dumps(params, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(blob).hexdigest()


def equity_hash(curve: list[float]) -> str:
    """SHA-256 equity-кривой (округление 4 знака) — отпечаток результата прогона."""
    blob = json.dumps([round(float(x), 4) for x in curve]).encode()
    return hashlib.sha256(blob).hexdigest()


def resolve_end_ms(end_date: str | None = None) -> int:
    """Детерминированный end_ms окна данных (миллисекунды UTC).

    - end_date задан ('YYYY-MM-DD'): конец этого дня (00:00 следующего дня UTC),
      т.е. окно включает весь указанный день.
    - иначе: floor «сейчас» до часа. Кэш свечей всё равно делает прогон
      воспроизводимым при одинаковых inputs.
    """
    if end_date:
        dt = datetime.strptime(end_date, "%Y-%m-%d")  # noqa: DTZ007 — tz на след. строке (.replace(tzinfo=UTC))
        dt = (dt + timedelta(days=1)).replace(tzinfo=UTC)
        return int(dt.timestamp() * 1000)
    now = datetime.now(UTC)
    floored = now.replace(minute=0, second=0, microsecond=0)
    return int(floored.timestamp() * 1000)


def _fmt_ms(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M")


# ── данные ─────────────────────────────────────────────────────

def _cache_path(symbol: str, interval: str, start_ms: int, end_ms: int) -> Path:
    return KLINE_CACHE_DIR / f"{symbol}_{interval}_{start_ms}_{end_ms}.json"


def fetch_klines(symbol: str, interval: str, start_ms: int, end_ms: int,
                 use_cache: bool = True) -> list[dict]:
    """Детерминированно получить свечи для окна [start_ms, end_ms).

    Возвращает отсортированные по времени dict'ы {open_time, open, high, low,
    close, volume, turnover}. Кэшируются на диск — это и есть гарантия
    воспроизводимости.
    """
    KLINE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cp = _cache_path(symbol, interval, start_ms, end_ms)
    if use_cache and cp.exists():
        try:
            return json.loads(cp.read_text())
        except Exception:
            pass  # битый кэш → перекачать

    from bybit_ws.api import bybit

    batch_limit = 200
    all_klines: list[list] = []
    current = end_ms
    while current > start_ms:
        url = (f"/v5/market/kline?category=linear&symbol={symbol}"
               f"&interval={interval}&limit={batch_limit}&end={current}")
        resp = bybit("GET", url)
        if resp.get("retCode") != 0:
            raise RuntimeError(f"Bybit kline error for {symbol}: "
                               f"{resp.get('retMsg')} (retCode={resp.get('retCode')})")
        batch = resp["result"]["list"]
        if not batch:
            break
        all_klines = batch + all_klines
        oldest = int(batch[-1][0])  # Bybit отдаёт DESC: последний элемент — самый старый
        current = oldest - 1
        if oldest <= start_ms:
            break

    # Дедупликация + фильтр по нижней границе окна
    seen: set[int] = set()
    klines: list[dict] = []
    for k in all_klines:
        ts = int(k[0])
        if ts < start_ms or ts in seen:
            continue
        seen.add(ts)
        klines.append({
            "open_time": ts,
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
            "volume": float(k[5]),
            "turnover": float(k[6]),
        })
    klines.sort(key=lambda x: x["open_time"])

    if not klines:
        raise ValueError(f"Нет свечей для {symbol} в окне {_fmt_ms(start_ms)}..{_fmt_ms(end_ms)}")

    cp.write_text(json.dumps(klines))
    return klines


def data_hash(klines: list[dict]) -> str:
    """SHA-256 входных свечей — отпечаток данных в манифесте."""
    blob = json.dumps(klines, sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()


# ── funding ────────────────────────────────────────────────────

def load_funding(symbol: str, db_path=None) -> list[tuple[int, float]]:
    """Фандинг-платежи по символу из funding_log: [(ts_sec, cash_flow)].

    Знак как у Bybit: минус = заплатили. Нет БД/таблицы → пустой список.
    """
    path = Path(db_path or STATE_DB_PATH)
    if not path.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT ts, cash_flow FROM funding_log WHERE symbol=? ORDER BY ts",
                (symbol,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    return [(int(ts), float(cf)) for ts, cf in rows]


def funding_in_window(rows: list[tuple[int, float]], open_ms: int, close_ms: int) -> float:
    """Сумма cash_flow за время удержания позиции [open_ms, close_ms]; нет записей → 0.0."""
    lo, hi = open_ms // 1000, close_ms // 1000
    return sum(cf for ts, cf in rows if lo <= ts <= hi)


# ── симуляция ──────────────────────────────────────────────────

def load_exit_klines(symbol: str, params: dict, start_ms: int, end_ms: int):
    """Младший ТФ для выходов, если params['exit_interval'] задан (иначе None).

    Живой контур входит по дневкам, а выходит внутри дня (цикл 30с). Без младшего
    ТФ движок проверяет SL/TP только по дневному high/low и потому видит другие
    сделки (WR 17–37% против живых 68%).
    """
    iv = params.get("exit_interval")
    return fetch_klines(symbol, str(iv), start_ms, end_ms) if iv else None


def _fine_slice(fine_times: list[int], open_time: int, prev_open_time: int) -> tuple[int, int]:
    """Границы младших баров, попадающих в грубый бар [open_time, next open_time)."""
    return (bisect_left(fine_times, open_time),
            bisect_left(fine_times, open_time + (open_time - prev_open_time)))


def _advance_fine(exchange, fine: list[dict], lo: int, hi: int, trail_fn=None) -> bool:
    """Прогнать открытую позицию по младшим барам slice'а. True — позиция закрылась."""
    for j in range(lo, hi):
        exchange.advance(fine[j])
        if not exchange.position:
            return True
        if trail_fn:
            trail_fn(fine[j]["close"])
    return False


def simulate(klines: list[dict], symbol: str, initial_balance: float,
             params: dict, funding_db=None,
             exit_klines: list[dict] | None = None) -> tuple[list[dict], list[float]]:
    """Детерминированный прогон Bollinger Grid на заданных свечах.

    Логика зеркалит paper_trade.run_backtest: вход на Lower BB по 6-метричному
    скорингу, выход по SL/TP. Издержки внутри PaperExchange: вход maker 0.02%
    (PostOnly), выход taker 0.055% + проскальзывание 0.05%, плюс funding из
    funding_log(state.db) за время удержания (funding_db — override пути для
    тестов). Параметры (sl_pct, rr_ratio, min_score, bb_period, ...)
    берутся из `params`.

    Возвращает (trades, equity_curve).
    """
    sl_pct = float(params.get("sl_pct", DEFAULT_SL_PCT))
    rr_ratio = float(params.get("rr_ratio", 2.0))
    risk_pct = float(params.get("risk_pct", 5.0))
    min_score = int(params.get("min_score", MIN_SCORE))
    bb_period = int(params.get("bb_period", 20))
    bb_std = float(params.get("bb_std_mult", 2.0))
    atr_ratio_threshold = params.get("atr_ratio_threshold", None)
    # ATR-выходы (None ⇒ старое поведение: фикс. sl_pct и tp = sl_pct*rr_ratio).
    # Живой код: SL = clamp(1.5*ATR/entry, 3%, 10%) (unified_sl.py:233),
    # TP = k*ATR (auto_tp.py ATR_TP_LEVELS / REGIME_TP_MULTIPLIERS).
    sl_atr_mult = params.get("sl_atr_mult")
    tp_atr_mult = params.get("tp_atr_mult")
    sl_clamp = params.get("sl_clamp", (0.03, 0.10))
    time_stop_bars = params.get("time_stop_bars")


    funding_rows = load_funding(symbol, funding_db)
    exchange = PaperExchange(symbol, klines, initial_balance,
                             funding_fn=lambda o, c: funding_in_window(funding_rows, o, c))
    # bars до warmup не выбрасываем: BB считается по истории, иначе окно короче
    # warmup+bb_period не даёт ни одного входа (walk-forward на 30 днях = 0 сделок)
    # warmup не может съесть окно целиком: на коротком окне режет до половины
    warmup = int(params.get("warmup_bars", max(50, bb_period + 1)))
    warmup = min(warmup, max(bb_period, len(klines) // 2))
    closes: list[float] = [b["close"] for b in klines[:warmup]]
    equity_curve = [initial_balance]

    entry_bar: int | None = None
    # ponytail: младший ТФ только для проверки выходов; вход считается по грубому бару.
    fine_times = [b["open_time"] for b in exit_klines] if exit_klines else []
    # Трейлинг/BE как unified_sl — опция params['trail']; по умолчанию выключен,
    # чтобы baseline-метрики не менялись молча.
    trail_fn = None
    if params.get("trail"):
        tight = float(params.get("trail_tight_pct", 3.0))
        gap = float(params.get("trail_gap", 0.01))
        trail_fn = lambda mark: exchange.trail(mark, tight, gap)
    for i in range(warmup, len(klines)):
        k = klines[i]
        if exit_klines and exchange.position:
            lo, hi = _fine_slice(fine_times, k["open_time"], klines[i - 1]["open_time"])
            if hi > lo:
                _advance_fine(exchange, exit_klines, lo, hi, trail_fn)
            else:
                exchange.advance(k)   # дырка в младших данных — проверяем грубым баром
                if trail_fn and exchange.position:
                    trail_fn(k["close"])
        else:
            exchange.advance(k)
            if trail_fn and exchange.position:
                trail_fn(k["close"])
        closes.append(k["close"])

        if exchange.position:
            # hard time-stop: держим не дольше time_stop_bars свечей (закрытие по close)
            if time_stop_bars and entry_bar is not None and i - entry_bar >= time_stop_bars:
                exchange._close_position(k["close"], "TIME", k["open_time"])
                entry_bar = None
            equity_curve.append(exchange.equity)
            continue

        bb = calc_bb(closes, period=bb_period, std_mult=bb_std)
        if not bb:
            equity_curve.append(exchange.equity)
            continue

        long_score = score_coin(bb, k["turnover"], closes, "Buy")
        short_score = score_coin(bb, k["turnover"], closes, "Sell")

        best, best_side = None, None
        if long_score and long_score["score"] >= min_score:
            best, best_side = long_score, "Buy"
        if short_score and short_score["score"] >= min_score and (not best or short_score["score"] > best["score"]):
            best, best_side = short_score, "Sell"

        if not best:
            equity_curve.append(exchange.equity)
            continue

        # ── Экспериментальные гейты входа (06.12.2026): force_side + trend_filter ──
        fs = params.get("force_side")
        if fs:
            sc = long_score if fs == "Buy" else short_score
            if not (sc and sc["score"] >= min_score):
                equity_curve.append(exchange.equity)
                continue
            best, best_side = sc, fs
        tf = params.get("trend_filter")
        if tf and best:
            n = int(tf)
            if len(closes) > n:
                sma = sum(closes[-n:]) / n
                if (best_side == "Buy" and k["close"] < sma) or \
                   (best_side == "Sell" and k["close"] > sma):
                    equity_curve.append(exchange.equity)
                    continue

        # Экспериментальный гейт: режим-маска, выровненная по барам klines.
        # regime_mask = (allow_buy, allow_sell) — списки bool длиной len(klines).
        rm = params.get("regime_mask")
        if rm and best:
            allow_buy, allow_sell = rm
            ok = allow_buy[i] if best_side == "Buy" else allow_sell[i]
            if not ok:
                equity_curve.append(exchange.equity)
                continue

        # Инверсия сигнала (эксперимент «пробой вместо отскока»): те же моменты
        # входа и тот же порог min_score, сторона меняется на противоположную.
        if params.get("invert"):
            best_side = "Sell" if best_side == "Buy" else "Buy"

        entry = k["close"]
        atr = calc_atr(klines, i)
        risk_amount = exchange.balance * (risk_pct / 100)
        if sl_atr_mult and atr > 0:
            lo, hi = sl_clamp
            sl_dist = max(lo, min(hi, float(sl_atr_mult) * atr / entry))
        else:
            sl_dist = sl_pct
        qty = risk_amount / (entry * sl_dist) if sl_dist > 0 else 0.0

        # Volatility gate: skip entry if ATR spikes above baseline * threshold
        if atr_ratio_threshold is not None:
            try:
                start_j = max(0, i - 20)
                baseline_vals = [calc_atr(klines, j) for j in range(start_j, i)]
                baseline_atr = mean(baseline_vals) if baseline_vals else 0.0
            except Exception:
                baseline_atr = 0.0
            ratio = atr / baseline_atr if baseline_atr and baseline_atr > 0 else 0.0
            if ratio > atr_ratio_threshold:
                equity_curve.append(exchange.equity)
                continue

        if tp_atr_mult and atr > 0:
            tp_dist = float(tp_atr_mult) * atr / entry
        else:
            tp_dist = sl_dist * rr_ratio

        if best_side == "Buy":
            sl = entry * (1 - sl_dist)
            tp = entry * (1 + tp_dist) if atr > 0 else None
            exchange.open_long(entry, sl, tp, qty, k["open_time"])
        else:
            sl = entry * (1 + sl_dist)
            tp = entry * (1 - tp_dist) if atr > 0 else None
            exchange.open_short(entry, sl, tp, qty, k["open_time"])
        entry_bar = i

        equity_curve.append(exchange.equity)

    # EOD: закрыть хвостовую позицию по цене последней свечи
    if exchange.position:
        exchange._close_position(klines[-1]["close"], "EOD", klines[-1]["open_time"])

    return exchange.trades, equity_curve


# ── метрики ────────────────────────────────────────────────────

def _finite(v: float) -> float | None:
    return v if math.isfinite(v) else None


def compute_metrics(trades: list[dict], equity_curve: list[float],
                    initial_balance: float, interval: str = "D") -> dict:
    """WR, PF, avg_win, avg_loss, max_dd, n_trades (+ PnL, Sharpe, pct-версии)."""
    n = len(trades)
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    n_wins, n_losses = len(wins), len(losses)

    win_rate = n_wins / n * 100 if n else 0.0

    gross_profit = sum(t["pnl"] for t in wins)
    gross_loss = abs(sum(t["pnl"] for t in losses))
    if gross_loss > 0:
        profit_factor = gross_profit / gross_loss
    elif gross_profit > 0:
        profit_factor = float("inf")
    else:
        profit_factor = 0.0

    avg_win = mean([t["pnl"] for t in wins]) if wins else 0.0
    avg_loss = mean([t["pnl"] for t in losses]) if losses else 0.0
    avg_win_pct = mean([t["pnl_pct"] for t in wins]) if wins else 0.0
    avg_loss_pct = mean([t["pnl_pct"] for t in losses]) if losses else 0.0

    total_fees = sum(t.get("fee", 0.0) for t in trades)
    total_funding = sum(t.get("funding", 0.0) for t in trades)

    peak = initial_balance
    max_dd = 0.0
    for eq in equity_curve:
        peak = max(peak, eq)
        dd = (peak - eq) / peak * 100 if peak > 0 else 0.0
        max_dd = max(max_dd, dd)

    final_equity = equity_curve[-1] if equity_curve else initial_balance
    total_pnl = final_equity - initial_balance
    total_pnl_pct = (final_equity / initial_balance - 1) * 100 if initial_balance else 0.0

    # Sharpe (годовой, по возвратам equity-кривой)
    sharpe = 0.0
    if len(equity_curve) > 2:
        rets = [equity_curve[i] / equity_curve[i - 1] - 1
                for i in range(1, len(equity_curve)) if equity_curve[i - 1] > 0]
        if len(rets) > 1:
            std_ret = stdev(rets)
            if std_ret > 0:
                interval_minutes = 1440 if interval == "D" else int(interval)
                sharpe = (mean(rets) / std_ret) * math.sqrt(365 * (1440 // interval_minutes))

    return {
        "n_trades": n,
        "wins": n_wins,
        "losses": n_losses,
        "win_rate": round(win_rate, 4),
        "profit_factor": _finite(profit_factor),
        "avg_win": round(avg_win, 6),
        "avg_loss": round(avg_loss, 6),
        "avg_win_pct": round(avg_win_pct, 4),
        "avg_loss_pct": round(avg_loss_pct, 4),
        "max_drawdown_pct": round(max_dd, 4),
        "total_pnl": round(total_pnl, 4),
        "total_pnl_pct": round(total_pnl_pct, 4),
        "sharpe_ratio": round(sharpe, 4),
        "final_equity": round(final_equity, 4),
        "total_fees": round(total_fees, 6),
        "total_funding": round(total_funding, 6),
    }


# ── манифест ───────────────────────────────────────────────────

def build_manifest(params: dict, data_range: dict, commit: str | None,
                   kline_hash: str, timestamp_iso: str,
                   cfg_hash: str | None = None) -> dict:
    """Run-манифест: params, data_range, git_commit, data_hash + params_hash, config_hash."""
    return {
        "engine_version": ENGINE_VERSION,
        "params": params,
        "params_hash": params_hash(params),
        "data_range": data_range,
        "git_commit": commit,
        "timestamp": timestamp_iso,
        "data_hash": kline_hash,
        "config_hash": cfg_hash,
        "fees_model": "maker_entry_taker_exit",
        "funding_model": "funding_log_sqlite",
    }


def write_run_file(run_id: int, record: dict) -> Path:
    """Материализовать run-запись в JSON-файл (осязаемый артефакт манифеста)."""
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    path = RUNS_DIR / f"run_{run_id}.json"
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False))
    return path
