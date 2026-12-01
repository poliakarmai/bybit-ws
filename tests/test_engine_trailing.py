"""Трейлинг SL в движке: монотонный сдвиг как tight-trail в unified_sl."""

from __future__ import annotations

import math

from bybit_ws.experiments import engine
from bybit_ws.paper_trade import PaperExchange

DAY = 86_400_000


def _daily(ts: int, close: float, low: float | None = None, high: float | None = None) -> dict:
    return {"open_time": ts, "open": close, "high": high or close + 0.5,
            "low": low or close - 0.5, "close": close, "volume": 1.0, "turnover": 1e6}


def test_trail_only_moves_in_profit_direction():
    """+3% → SL=mark×0.99; откат SL не двигает; ниже entry не опускает."""
    ex = PaperExchange("TEST", [])
    ex.open_long(100.0, 97.0, 120.0, 10.0, 0)
    ex.trail(104.0)
    assert ex.position["sl"] == 102.96
    ex.trail(101.0)                     # откат — SL стоит
    assert ex.position["sl"] == 102.96
    ex.trail(102.0)                     # +2% — порог не достигнут
    assert ex.position["sl"] == 102.96


def test_trail_short_moves_sl_down():
    ex = PaperExchange("TEST", [])
    ex.open_short(100.0, 103.0, 80.0, 10.0, 0)
    ex.trail(96.0)
    assert abs(ex.position["sl"] - 96.96) < 1e-6
    ex.trail(99.0)
    assert abs(ex.position["sl"] - 96.96) < 1e-6


def test_simulate_wires_trail_flag(monkeypatch):
    """params['trail'] действительно включает трейлинг внутри simulate."""
    start = 1_700_000_000_000 - 1_700_000_000_000 % DAY
    klines = [_daily(start + i * DAY, 100 + math.sin(i / 3)) for i in range(90)]
    params = {"min_score": -100, "sl_pct": 0.03, "rr_ratio": 2.0}
    calls = []
    orig = PaperExchange.trail
    monkeypatch.setattr(PaperExchange, "trail",
                        lambda self, mark, *a, **kw: (calls.append(mark), orig(self, mark, *a, **kw))[1])

    engine.simulate(klines, "TEST", 1000.0, params)
    assert calls == []
    engine.simulate(klines, "TEST", 1000.0, {**params, "trail": True})
    assert calls