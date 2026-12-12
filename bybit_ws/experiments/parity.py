"""Паритет live↔движок: восстановить сигнал движка на баре каждого живого входа.

Для каждой авто-сделки из trade_history берётся бар, в который попал entry_at,
считаются те же calc_bb/score_coin, что в engine.simulate, и сверяется
направление с направлением ПОЗИЦИИ (side в trade_history — сторона закрывающего
ордера: side='Buy' ⇒ позиция была SHORT, side='Sell' ⇒ LONG, см. AGENTS.md).

Использование:
    python3 -m bybit_ws.experiments.parity --days 30 --limit 40
    python3 -m bybit_ws.experiments.parity --days 60 --limit 10 --json
    python3 -m bybit_ws.experiments.parity --db /tmp/test.db --params-json p.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

from bybit_ws.experiments import engine

# Живой скан BB (auto_entry._get_bb_ws / main_async.fetch_all_bb_parallel) — дневки.
INTERVAL = "D"
BAR_MS = 86_400_000
WARMUP_BARS = 60          # > 50 warmup в engine.simulate и > bb_period
BALANCE = 1000.0          # as backtest_runner default; влияет только на qty


def load_live_trades(days: int, limit: int, db_path: Path | None = None) -> list[dict]:
    """Закрытые авто-сделки за окно (только SELECT). Нет БД/таблицы → []."""
    path = Path(db_path or engine.STATE_DB_PATH)
    if not path.exists():
        return []
    cutoff = int(time.time()) - days * 86_400
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT symbol, side, entry_at, entry_price, exit_reason, pnl, "
                "hold_hours, leverage FROM trade_history "
                "WHERE COALESCE(manual,0)=0 AND closed_at > ? "
                "ORDER BY closed_at DESC LIMIT ?",
                (cutoff, limit),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        raise RuntimeError(f"не читается {path}: {e}") from e
    keys = ("symbol", "side", "entry_at", "entry_price", "exit_reason",
            "pnl", "hold_hours", "leverage")
    return [dict(zip(keys, r)) for r in rows]


def position_side(side: str | None) -> str | None:
    """Сторона закрывающего ордера → сторона позиции (инвариант AGENTS.md)."""
    return {"Buy": "Short", "Sell": "Long"}.get(side or "")


def engine_signal(klines: list[dict], entry_ms: int, params: dict) -> dict:
    """Сигнал движка на баре входа: последний бар с open_time <= entry_ms.

    Тот же скоринг, что engine.simulate: bb по closes до бара включительно,
    сторона с максимальным score, вход только при score >= min_score.
    """
    idx = None
    for i, k in enumerate(klines):
        if k["open_time"] > entry_ms:
            break
        idx = i
    if idx is None:
        raise ValueError("нет свечей до момента входа")

    closes = [k["close"] for k in klines[: idx + 1]]
    bb = engine.calc_bb(closes, period=int(params["bb_period"]),
                        std_mult=float(params["bb_std_mult"]))
    if not bb:
        return {"engine_side": None, "engine_score": None, "engine_would_enter": False}

    min_score = int(params["min_score"])
    turnover = klines[idx]["turnover"]
    long_score = engine.score_coin(bb, turnover, closes, "Buy")
    short_score = engine.score_coin(bb, turnover, closes, "Sell")

    best, best_side = None, None
    if long_score and long_score["score"] >= min_score:
        best, best_side = long_score, "Buy"
    if (short_score and short_score["score"] >= min_score
            and (not best or short_score["score"] > best["score"])):
        best, best_side = short_score, "Sell"

    scores = [s["score"] for s in (long_score, short_score) if s]
    return {
        "engine_side": best_side,
        "engine_score": max(scores) if scores else None,
        "engine_would_enter": best is not None,
    }


def _fmt_row(r: dict) -> str:
    pos = r["live_position_side"] or "?"
    eng = r["engine_side"] or "-"
    score = r["engine_score"] if r["engine_score"] is not None else "-"
    match = "-" if r["direction_match"] is None else ("yes" if r["direction_match"] else "NO")
    enter = "yes" if r["engine_would_enter"] else "no"
    pnl = r["pnl"] if r["pnl"] is not None else 0.0
    line = (f"{r['symbol']:<12} {pos:<6} {eng:<5} {score!s:>4} {match:<4} "
            f"{enter:<4} {pnl:>9.2f} {r['exit_reason'] or ''}")
    return line + (f"  ERR: {r['error']}" if r.get("error") else "")


def analyze(days: int, limit: int, db_path: Path | None, params: dict) -> dict:
    """Полный прогон: живые сделки → сигнал движка по каждой → сводка + simulate."""
    trades = load_live_trades(days, limit, db_path)
    rows: list[dict] = []

    by_symbol: dict[str, list[dict]] = {}
    for t in trades:
        by_symbol.setdefault(t["symbol"], []).append(t)

    sim_trades_total = 0
    for symbol, group in by_symbol.items():
        entries = [t["entry_at"] for t in group if t.get("entry_at")]
        try:
            if not entries:
                raise ValueError("entry_at пустой")
            start_ms = (min(entries) - WARMUP_BARS * 86400) * 1000
            end_ms = (max(entries) + 1) * 1000 + BAR_MS
            klines = engine.fetch_klines(symbol, INTERVAL, start_ms, end_ms)
        except Exception as e:  # битая сделка не валит прогон
            for t in group:
                rows.append({**t, "live_position_side": position_side(t["side"]),
                             "engine_side": None, "engine_score": None,
                             "engine_would_enter": False, "direction_match": None,
                             "error": f"{type(e).__name__}: {e}"})
            continue

        for t in group:
            live = position_side(t["side"])
            try:
                sig = engine_signal(klines, int(t["entry_at"] or 0) * 1000, params)
                match = (None if sig["engine_side"] is None
                         else (sig["engine_side"] == "Buy") == (live == "Long"))
                rows.append({**t, "live_position_side": live,
                             "direction_match": match, **sig})
            except Exception as e:
                rows.append({**t, "live_position_side": live, "engine_side": None,
                             "engine_score": None, "engine_would_enter": False,
                             "direction_match": None,
                             "error": f"{type(e).__name__}: {e}"})

        try:  # сколько сделок движок дал бы на тех же свечах
            sim, _ = engine.simulate(klines, symbol, BALANCE, params)
            sim_trades_total += len(sim)
        except Exception as e:
            rows.append({"symbol": symbol, "live_position_side": None,
                         "engine_side": None, "engine_score": None,
                         "engine_would_enter": False, "direction_match": None,
                         "pnl": None, "exit_reason": "SIM",
                         "error": f"{type(e).__name__}: {e}"})

    matched = sum(1 for r in rows if r["direction_match"] is True)
    comparable = sum(1 for r in rows if r["direction_match"] is not None)
    entered = sum(1 for r in rows if r["engine_would_enter"])
    n = len(rows)
    summary = {
        "trades": n,
        "direction_match": {"matched": matched, "of": comparable,
                            "pct": round(100 * matched / comparable, 1) if comparable else None},
        "engine_would_enter": {"n": entered, "of": n,
                               "pct": round(100 * entered / n, 1) if n else None},
        "engine_signals_total": {"engine": sim_trades_total, "live": len(trades)},
    }
    return {"interval": INTERVAL, "days": days,
            "params": params, "summary": summary, "rows": rows}


def fmt_report(res: dict) -> str:
    """Текстовая таблица + сводка с явными знаменателями."""
    s = res["summary"]
    lines = ["symbol       pos    eng   score match enter       pnl exit"]
    lines += [_fmt_row(r) for r in res["rows"]]
    dm, ew, se = s["direction_match"], s["engine_would_enter"], s["engine_signals_total"]
    pct = f"{dm['pct']:.1f}%" if dm["pct"] is not None else "н/д"
    lines.append("")
    lines.append(f"Сделок: {s['trades']} (интервал {res['interval']}, {res['days']} дн.)")
    lines.append(f"Направление совпало: {dm['matched']}/{dm['of']} ({pct})")
    lines.append(f"Движок взял бы живой вход: {ew['n']}/{ew['of']} "
                 f"({ew['pct'] if ew['pct'] is not None else 0:.1f}%)")
    lines.append(f"Сделок движка за окно: {se['engine']} против {se['live']} живых")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Паритет живой истории и сигналов движка: единственный вход, читающий state.db.

    Читает `trade_history` через `analyze` -> `load_live_trades`, где SQLite
    открывается read-only (`mode=ro`, путь по умолчанию `engine.STATE_DB_PATH`
    или `--db`); свечи для пересчёта сигнала берутся из `engine.fetch_klines`
    (кэш/Bybit REST). Печатает отчёт (`fmt_report`) или JSON при `--json` и
    возвращает 0; 2 — при `--params-json` не с JSON-объектом, 1 — если `analyze`
    упал. Записей в БД, файлов и ордеров не делает — только чтение и stdout.
    """
    p = argparse.ArgumentParser(description="Паритет live-сделок и сигналов движка")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--limit", type=int, default=40)
    p.add_argument("--db", type=Path, default=None, help="путь к state.db (для тестов)")
    p.add_argument("--params-json", type=Path, default=None)
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)

    params = dict(engine.DEFAULT_PARAMS)
    if a.params_json:
        raw = json.loads(a.params_json.read_text())
        if not isinstance(raw, dict):
            print("params-json должен быть JSON-объектом", file=sys.stderr)
            return 2
        params.update(raw)

    try:
        res = analyze(a.days, a.limit, a.db, params)
    except Exception as e:
        print(f"Ошибка: {e}", file=sys.stderr)
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2) if a.json else fmt_report(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
