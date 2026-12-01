"""Младший ТФ для выходов: движок проверяет SL/TP внутри дня, а не по дневному high/low."""

from __future__ import annotations

from bybit_ws.experiments import engine
from bybit_ws.paper_trade import PaperExchange

DAY = 86_400_000


def _daily(ts: int, close: float, low: float | None = None, high: float | None = None) -> dict:
    return {"open_time": ts, "open": close, "high": high or close + 0.5,
            "low": low or close - 0.5, "close": close, "volume": 1.0, "turnover": 1e6}


def test_fine_slice_covers_one_coarse_bar():
    """Слайс младших баров = ровно один грубый бар, без заезда за границу."""
    start = 1_700_000_000_000 - 1_700_000_000_000 % DAY
    fine = [start + i * 900_000 for i in range(2 * 96)]
    lo, hi = engine._fine_slice(fine, start + DAY, start)
    assert hi - lo == 96
    assert fine[lo] == start + DAY and fine[hi - 1] == start + DAY + 95 * 900_000


def test_tp_first_on_fine_bars_sl_first_on_coarse():
    """Грубый бар: SL проверяется первым → SL. Младшие бары: TP достигнут раньше → TP."""
    start = 1_700_000_000_000 - 1_700_000_000_000 % DAY
    coarse_bar = _daily(start + DAY, 100.0, low=90.0, high=120.0)

    coarse = PaperExchange("TEST", [coarse_bar])
    coarse.open_long(100.0, 97.0, 106.0, 10.0, start)
    coarse.advance(coarse_bar)
    assert coarse.trades[-1]["reason"] == "SL"

    fine = [_daily(start + DAY + i * 900_000, 100.0, low=100.0, high=100.5) for i in range(96)]
    fine[0] = _daily(start + DAY, 100.0, low=100.0, high=110.0)     # TP 106 достигнут
    fine[1] = _daily(start + DAY + 900_000, 100.0, low=90.0, high=100.5)

    precise = PaperExchange("TEST", fine)
    precise.open_long(100.0, 97.0, 106.0, 10.0, start)
    assert engine._advance_fine(precise, fine, 0, len(fine)) is True
    assert precise.trades[-1]["reason"] == "TP"


def test_simulate_uses_exit_klines():
    """Интеграция: тот же вход, разные выходы — из-за разрешения данных."""
    import math

    start = 1_700_000_000_000 - 1_700_000_000_000 % DAY
    klines = [_daily(start + i * DAY, 100 + math.sin(i / 3)) for i in range(120)]
    # бар, где внутри дня есть и SL, и TP: грубый движок берёт SL (проверяется первым)
    klines[90] = _daily(start + 90 * DAY, 100 + math.sin(90 / 3), low=70.0, high=130.0)
    params = {"min_score": -100, "sl_pct": 0.03, "rr_ratio": 2.0, "risk_pct": 5.0}

    coarse, _ = engine.simulate(klines, "TEST", 1000.0, params)
    assert coarse and coarse[0]["reason"] == "SL"
    entry, exit_day = coarse[0]["entry"], coarse[0]["exit_time"] // DAY

    # Младшие бары только за день выхода: сначала цена уходит выше TP, потом ниже SL.
    fine = [_daily(exit_day * DAY + i * 900_000, entry * 1.2) for i in range(96)]
    fine[0] = _daily(exit_day * DAY, entry * 1.2, low=entry * 1.2, high=entry * 1.5)
    fine[1] = _daily(exit_day * DAY + 900_000, entry * 0.5, low=entry * 0.5, high=entry * 1.2)
    fine_trades, _ = engine.simulate(klines, "TEST", 1000.0, params, exit_klines=fine)

    assert fine_trades and fine_trades[0]["reason"] == "TP"
    assert fine_trades[0]["entry_time"] == coarse[0]["entry_time"]