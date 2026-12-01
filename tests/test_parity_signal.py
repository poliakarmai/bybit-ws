"""Тесты паритет-модуля: маппинг side→позиция и сигнал движка на синтетике.

Без сети и без боевой БД: свечи строятся в памяти, trade_history — во временном
sqlite-файле.
"""

import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bybit_ws.experiments import engine, parity

DAY = 86_400_000
BASE_MS = 1_700_000_000_000 // DAY * DAY


def _klines(closes: list[float], turnover: float = 2_000_000_000.0) -> list[dict]:
    return [{"open_time": BASE_MS + i * DAY, "open": c, "high": c, "low": c,
             "close": c, "volume": 1000.0, "turnover": turnover}
            for i, c in enumerate(closes)]


def test_side_maps_to_position_side():
    """side — сторона закрывающего ордера: Buy ⇒ SHORT, Sell ⇒ LONG."""
    assert parity.position_side("Buy") == "Short"
    assert parity.position_side("Sell") == "Long"
    assert parity.position_side(None) is None
    assert parity.position_side("") is None


def test_engine_signal_uses_entry_bar_and_matches_direction():
    """Падающий ряд: движок даёт Buy (LONG); живой side='Sell' ⇒ позиция LONG ⇒ совпало."""
    klines = _klines([200 - i for i in range(80)])
    entry_ms = klines[79]["open_time"] + 1000

    sig = parity.engine_signal(klines, entry_ms, dict(engine.DEFAULT_PARAMS))

    assert sig["engine_side"] == "Buy"
    assert sig["engine_score"] >= engine.MIN_SCORE
    assert sig["engine_would_enter"] is True
    # сигнал считается ровно по closes до бара входа включительно
    assert sig == parity.engine_signal(klines[:80], klines[79]["open_time"],
                                       dict(engine.DEFAULT_PARAMS))
    assert parity.position_side("Sell") == "Long"


def test_engine_signal_below_min_score_does_not_enter():
    """Флэт с малой волатильностью: score обеих сторон ниже MIN_SCORE ⇒ нет входа."""
    closes = [100.0] * 80
    closes[65] = 105.0  # раздувает std, чтобы bb_pos был в середине канала
    klines = _klines(closes, turnover=2_000_000.0)
    entry_ms = klines[79]["open_time"]

    sig = parity.engine_signal(klines, entry_ms, dict(engine.DEFAULT_PARAMS))

    assert sig["engine_score"] is not None
    assert sig["engine_score"] < engine.MIN_SCORE
    assert sig["engine_would_enter"] is False
    assert sig["engine_side"] is None


def test_engine_signal_no_bar_before_entry_raises():
    klines = _klines([100 + i for i in range(30)])
    with pytest.raises(ValueError):
        parity.engine_signal(klines, BASE_MS - 1, dict(engine.DEFAULT_PARAMS))


def test_load_live_trades_filters_manual_and_window(tmp_path: Path):
    db = tmp_path / "state.db"
    con = sqlite3.connect(db)
    con.execute("""CREATE TABLE trade_history (
        id INTEGER PRIMARY KEY, symbol TEXT, side TEXT, entry_at INTEGER,
        entry_price REAL, exit_reason TEXT, pnl REAL, hold_hours REAL,
        leverage REAL, manual INTEGER, closed_at INTEGER)""")
    now = int(time.time())
    con.executemany(
        "INSERT INTO trade_history (symbol, side, entry_at, entry_price, "
        "exit_reason, pnl, hold_hours, leverage, manual, closed_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        [("BTCUSDT", "Buy", now - 3600, 60000.0, "TP", 12.5, 1.0, 7.0, 0, now - 60),
         ("ETHUSDT", "Sell", now - 7200, 3000.0, "SL", -5.0, 2.0, 5.0, 1, now - 60),
         ("SOLUSDT", "Sell", now - 30 * 86400, 150.0, "TP", 3.0, 24.0, 3.0, 0,
          now - 30 * 86400 + 3600)],
    )
    con.commit()
    con.close()

    rows = parity.load_live_trades(days=7, limit=10, db_path=db)

    assert [r["symbol"] for r in rows] == ["BTCUSDT"]  # manual и старое отфильтрованы
    assert rows[0]["leverage"] == 7.0
    assert parity.position_side(rows[0]["side"]) == "Short"

    assert parity.load_live_trades(days=7, limit=10, db_path=tmp_path / "nope.db") == []
    assert parity.load_live_trades(days=40, limit=1, db_path=db)[0]["symbol"] == "BTCUSDT"
