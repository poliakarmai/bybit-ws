"""Тесты flat_alarms: порт ядра flatline + цикл-хук check_flat_alarms.

Ядро — чистые функции (crossed/distance/trailing/latch/score/wick/funding);
цикл-хук — события только на переходах состояний и запись состояния в файл.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bybit_ws.flat_alarms as fa


def _cfg(tmp_path, alerts):
    p = tmp_path / 'alarms.json'
    p.write_text(__import__('json').dumps({'alerts': alerts}), encoding='utf-8')
    return str(p)


def _st(tmp_path):
    return str(tmp_path / 'state.json')


def test_crossed_edges():
    assert fa.crossed('BELOW', 99.0, 100.0)
    assert not fa.crossed('BELOW', 100.0, 100.0)
    assert fa.crossed('ABOVE', 101.0, 100.0)
    assert not fa.crossed('ABOVE', 99.0, 100.0)
    assert not fa.crossed('BELOW', 0.0, 100.0)


def test_distance_sign():
    assert fa.distance_pct('BELOW', 98.0, 100.0) == pytest.approx(-2.0)
    assert fa.distance_pct('BELOW', 104.0, 100.0) == pytest.approx(4.0)
    assert fa.distance_pct('ABOVE', 98.0, 100.0) == pytest.approx(2.0)


def test_trailing_never_loosens():
    assert fa.effective_trigger('BELOW', 100.0, True, 110.0, 2.0) == pytest.approx(107.8)
    assert fa.effective_trigger('BELOW', 100.0, True, 101.0, 2.0) == 100.0
    assert fa.effective_trigger('ABOVE', 100.0, True, 90.0, 2.0) == pytest.approx(91.8)
    assert fa.effective_trigger('ABOVE', 100.0, True, 99.0, 2.0) == 100.0
    assert fa.effective_trigger('BELOW', 100.0, False, 110.0, 2.0) == 100.0


def test_latch_holds_through_bounce_and_clears_on_ack():
    a = {'id': 'x', 'symbol': 'BTC', 'direction': 'BELOW', 'trigger': 100.0,
         'warn_on': True, 'warn_pct': 2.0, 'trailing': False,
         'latched': False, 'silenced': False, 'snooze_until_ms': 0, 'triggered_at_ms': 0}
    row = fa.evaluate_alert(a, {'BTC': 99.0}, 1000)
    assert row['state'] == 'ALARM_TRIGGERED' and row['latched']
    a.update({k: row[k] for k in ('latched', 'triggered_at_ms', 'peak_price')})
    row = fa.evaluate_alert(a, {'BTC': 103.0}, 1001)  # откат выше линии
    assert row['alarm'] and row['latched']
    row = fa.evaluate_alert(a, {'BTC': 103.0}, 1002, op='ack', ack_ids=['x'])
    assert row['state'] == 'ARMED' and not row['latched']
    # цена выше линии — silence снимается, следующий пробой снова сработает
    row2 = fa.evaluate_alert(a, {'BTC': 99.0}, 1003)
    assert row2['alarm']


def test_snooze_and_warning_zone():
    a = {'id': 'x', 'symbol': 'BTC', 'direction': 'BELOW', 'trigger': 100.0,
         'warn_on': True, 'warn_pct': 2.0, 'trailing': False, 'latched': False,
         'silenced': False, 'snooze_until_ms': 0, 'triggered_at_ms': 0}
    row = fa.evaluate_alert(a, {'BTC': 101.0}, 1000)
    assert row['state'] == 'WARNING'
    a['latched'] = True
    a['triggered_at_ms'] = 1
    row = fa.evaluate_alert(a, {'BTC': 99.0}, 1000, op='snooze', ack_ids=['x'], snooze_ms=60000)
    assert row['snoozed'] and not row['alarm'] and row['state'] == 'SNOOZED'


def test_score():
    assert fa.score_of('TRIGGERED', 0.0) == 100
    assert fa.score_of('NO_PRICE', 0.0) == 0
    assert fa.score_of('SAFE', 5.0) == 0
    assert 0 < fa.score_of('SAFE', 2.5) < 99


def test_wick_and_funding():
    s = [{'at': 0, 'price': 100.0}, {'at': 1000, 'price': 102.0}, {'at': 2000, 'price': 98.0}]
    w = fa.wick_move(s, 2000, window_ms=60000)
    assert w['high'] == 102.0 and w['low'] == 98.0
    assert fa.funding_against_side(0.01, 'long') and fa.funding_against_side(-0.01, 'short')
    assert not fa.funding_against_side(0.01, 'short')
    assert fa.funding_against_side(0.01, 'BELOW')


def test_cycle_hook_events_on_transitions(tmp_path):
    cfg = _cfg(tmp_path, [{'id': 'btc', 'symbol': 'BTCUSDT', 'direction': 'BELOW',
                           'trigger': 48000, 'warn_pct': 2.0}])
    st = _st(tmp_path)
    ev = fa.check_flat_alarms(prices={'BTCUSDT': 49000}, now_ms=1000, config_path=cfg, state_path=st)
    assert ev == []
    ev = fa.check_flat_alarms(prices={'BTCUSDT': 48200}, now_ms=2000, config_path=cfg, state_path=st)
    assert [k for k, _ in ev] == ['warn']
    ev = fa.check_flat_alarms(prices={'BTCUSDT': 47900}, now_ms=3000, config_path=cfg, state_path=st)
    assert [k for k, _ in ev] == ['alarm']
    ev = fa.check_flat_alarms(prices={'BTCUSDT': 49000}, now_ms=4000, config_path=cfg, state_path=st)
    assert ev == []  # латч держится, повторного алерта нет
    ev = fa.check_flat_alarms(prices={'BTCUSDT': 49000}, now_ms=5000, config_path=cfg, state_path=st)
    assert ev == []
    assert fa.load_state(st)['btc']['latched'] is True


def test_cycle_hook_uses_positions_mark_and_feed_lost(tmp_path):
    cfg = _cfg(tmp_path, [{'id': 'btc', 'symbol': 'BTCUSDT', 'direction': 'BELOW', 'trigger': 100.0}])
    st = _st(tmp_path)
    ev = fa.check_flat_alarms(positions={'BTCUSDT': {'mark': 99.0}}, now_ms=1000,
                              config_path=cfg, state_path=st)
    assert [k for k, _ in ev] == ['alarm']
    # цен нет ни в positions, ни в WS — feed_lost один раз на переходе, не каждый цикл
    ev = fa.check_flat_alarms(positions={}, now_ms=2000, config_path=cfg, state_path=st)
    assert [k for k, _ in ev] == ['feed_lost']
    ev = fa.check_flat_alarms(positions={}, now_ms=3000, config_path=cfg, state_path=st)
    assert ev == []
    # цены вернулись — одно событие восстановления
    ev = fa.check_flat_alarms(positions={'BTCUSDT': {'mark': 100.5}}, now_ms=4000,
                              config_path=cfg, state_path=st)
    assert [k for k, _ in ev] == ['warn']


def test_no_alarms_is_noop(tmp_path):
    assert fa.check_flat_alarms(prices={'BTCUSDT': 1.0}, config_path=_cfg(tmp_path, []),
                                state_path=_st(tmp_path)) == []
