"""Тест инверсии сигнала в бэктест-движке (`params['invert']`).

Эксперимент «пробой вместо отскока»: те же моменты входа и тот же порог
`min_score`, но сторона меняется на противоположную. Проверяем ровно это и
ничего больше: гейт входа инверсией не трогается, зеркалится только сторона.

Запуск:
    cd /home/openclaw/bybit-ws && python3 -m pytest tests/test_engine_invert.py -q
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from bybit_ws.experiments.engine import simulate

T0 = 1_700_000_000_000


def make_klines(n_bars: int = 80, spike_start: int = 65) -> list[dict]:
    """Синтетика как в `test_engine_fees`: стабильно → крах → отскок (даёт входы)."""
    klines: list[dict] = []
    for i in range(n_bars):
        ts = T0 + i * 60_000
        if i < spike_start:
            p, hi, lo, close = 100.0, 100.5, 99.7, 100.0
        elif i == spike_start:
            p, hi, lo, close = 100.0, 100.5, 78.0, 80.0
        elif i < spike_start + 5:
            p = 80.0 + (i - spike_start)
            hi, lo, close = p + 2.0, p - 1.0, p + 1.0
        else:
            p = 100.0 + (i - spike_start - 5) * 0.5
            hi, lo, close = p + 8.0, p - 6.0, p + 1.0
        klines.append({'open_time': ts, 'open': p, 'high': hi, 'low': lo,
                       'close': close, 'volume': 200_000,
                       'turnover': 200_000 * p})
    return klines


PARAMS = {'sl_pct': 0.05, 'rr_ratio': 2.0, 'risk_pct': 5.0}


def _run(invert: bool, **overrides):
    params = {**PARAMS, **overrides}
    if invert:
        params['invert'] = True
    trades, _ = simulate(make_klines(), 'TESTUSDT', 1000.0, params,
                         funding_db='/nonexistent/state.db')
    return trades


def test_invert_opens_mirror_side_at_same_moment():
    base = _run(False)
    inv = _run(True)

    assert base and inv, 'синтетика должна давать хотя бы один вход'
    first, mirror = base[0], inv[0]
    # Тот же бар и та же цена входа — сигнал не сместился.
    assert first['entry_time'] == mirror['entry_time']
    assert first['entry'] == mirror['entry']
    # Сторона зеркальная.
    assert first['side'] == 'Buy' and mirror['side'] == 'Sell'


def test_invert_does_not_change_entry_gate():
    """Инверсия не открывает вход там, где гейт молчит."""
    impossible = {'min_score': 10_000}
    assert _run(False, **impossible) == []
    assert _run(True, **impossible) == []


def test_invert_default_off():
    params = dict(PARAMS)
    trades, _ = simulate(make_klines(), 'TESTUSDT', 1000.0, params,
                         funding_db='/nonexistent/state.db')
    assert trades == _run(False)