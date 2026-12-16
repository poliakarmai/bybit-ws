"""Golden-тест gridsignal_scanner: поведение score_coin/score_short на синтетике.

Значения зафиксированы ДО рефакторинга (перевод формул в signal_scoring) —
ловят любую смену поведения сканера, включая авто-пропуски и ML fail-open.
Свечи синтетические: [start, open, high, low, close, volume, turnover].
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gridsignal_scanner as gs

BASE_MS = 1_700_000_000_000
DAY_MS = 86_400_000


def _mk(closes: list[float]) -> list[list]:
    return [[BASE_MS + i * DAY_MS, str(c * 1.01), str(c * 1.02), str(c * 0.99),
             str(c), '1000', '1000000'] for i, c in enumerate(closes)]


DECLINING = [100 - i * 1.5 for i in range(30)]   # падение → LONG-кандидат
RISING = [50 + i * 1.2 for i in range(30)]       # рост → SHORT-кандидат
FLAT = [100] * 30

TICKER = {'symbol': 'BTCUSDT', 'turnover24h': '600000000',
          'fundingRate': '0.00001', 'lastPrice': '70'}


@pytest.fixture
def candles_by_tf(monkeypatch, request):
    mapping = getattr(request, 'param', {})

    def fake(symbol, interval='D', limit=30):
        return _mk(mapping.get(interval, FLAT))

    monkeypatch.setattr(gs, 'get_candles', fake)
    monkeypatch.setattr(gs, 'get_top_tickers', lambda limit=50: [TICKER])


@pytest.mark.parametrize('candles_by_tf', [{'D': DECLINING}], indirect=True)
def test_score_coin_golden(candles_by_tf):
    """Golden LONG: зафиксировано до рефакторинга на signal_scoring."""
    res = gs.score_coin('BTCUSDT', TICKER)
    assert res is not None
    assert res['score'] == 9.4
    assert res['bb_pos'] == 8.8
    assert res['down_days'] == 15
    assert res['tier'] == 'S'
    assert res['mode'] == 'LONG'
    assert res['interval'] == 'D'
    assert res['ml_score'] is None      # joblib отсутствует → ML fail-open


@pytest.mark.parametrize('candles_by_tf', [{'D': RISING}], indirect=True)
def test_score_short_golden(candles_by_tf):
    """Golden SHORT: зафиксировано до рефакторинга на signal_scoring."""
    res = gs.score_short('BTCUSDT', TICKER)
    assert res is not None
    assert res['score'] == 6.5
    assert res['bb_pos'] == 91.2
    assert res['up_days'] == 0
    assert res['mode'] == 'SHORT'


@pytest.mark.parametrize('candles_by_tf', [{'D': DECLINING}], indirect=True)
def test_score_coin_autoskip_low_turnover(candles_by_tf):
    ticker = {'symbol': 'BTCUSDT', 'turnover24h': '500000', 'fundingRate': '0'}
    res = gs.score_coin('BTCUSDT', ticker)
    assert res is None


def test_score_coin_banned_symbol():
    res = gs.score_coin('BLESSUSDT', TICKER)
    assert res is None