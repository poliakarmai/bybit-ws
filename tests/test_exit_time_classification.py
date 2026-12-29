"""Классификация time-exit: выход по времени должен попадать в `exit_reason='Time'`.

Дефект (29.12.2026): `TIME_EXIT_HOURS = 6`, а `classify_exit` метил 'Time' только
при `hold_hours > 48` — ветка недостижима навсегда. В итоге 20 из 27 закрытий
time_exit легли в trade_history как 'NO_MATCH' (−17.85 USD), а сама длительность
в закрытиях из closed-pnl считалась мусорной (createdTime/updatedTime в мс с
разницей 4–6 мс → hold_hours = 1.39e-6).

Здесь проверяем:
1. порог 'Time' привязан к TIME_EXIT_HOURS (6ч), негативы — короткий hold и SL;
2. apply_time_exits пишет тег exit_tag:{sym}:{side} ДО отправки ордера;
3. импорт closed-pnl предпочитает свежий тег механизму по цене выхода.
"""
import time

import pytest

import bybit_ws.main_async as ma
from bybit_ws.state_db import StateDB

# ── (а) порог 'Time' ───────────────────────────────────────────────────

def test_classify_exit_time_at_6h():
    """6 часов в позиции — это time-exit, а не 'NO_MATCH'."""
    from bybit_ws.main_async import classify_exit
    assert classify_exit(0.1489, 0.1375, None, 6.0) == 'Time'


def test_classify_exit_short_hold_no_match():
    """Негатив: час в позиции и цена мимо SL — по-прежнему 'NO_MATCH'."""
    assert ma.classify_exit(0.1489, 0.1375, None, 1.0) == 'NO_MATCH'


def test_classify_exit_sl_stays_sl():
    """Негатив: уровень важнее длительности — выход по SL через 6ч это 'SL'."""
    assert ma.classify_exit(0.1375, 0.1375, None, 6.0) == 'SL'


# ── (б) тег до ордера ──────────────────────────────────────────────────

def test_apply_time_exits_writes_tag_before_order(tmp_path, monkeypatch):
    """Тег exit_tag:{sym}:{side} пишется ДО place_order — иначе закрытие
    может прийти в closed-pnl раньше тега и остаться 'NO_MATCH'."""
    import bybit_ws.time_exit as te
    from bybit_ws import state_db

    db = StateDB(path=str(tmp_path / 'state.db'))
    monkeypatch.setattr(state_db, 'db', db)

    events = []

    real_set_kv = db.set_kv

    def _set_kv(key, value):
        events.append(('set_kv', key, value))
        return real_set_kv(key, value)

    def _place_order(*a, **kw):
        events.append(('place_order', kw.get('order_link_id')))
        return {'retCode': 0, 'retMsg': 'OK'}

    monkeypatch.setattr(db, 'set_kv', _set_kv)
    monkeypatch.setattr(te, 'place_order', _place_order, raising=True)

    res = te.apply_time_exits([('XUSDT', 'TIME EXIT XUSDT: 6h в позиции', 1.0, 0, 'Buy')])
    assert res['closed'] == 1

    tag = db.get_kv('exit_tag:XUSDT:Buy')
    assert tag is not None, 'тег exit_tag:XUSDT:Buy не записан'
    assert tag['reason'] == 'Time'
    assert int(time.time()) - tag['ts'] <= 60

    keys = [e[0] for e in events]
    assert 'set_kv' in keys and 'place_order' in keys
    assert keys.index('set_kv') < keys.index('place_order'), (
        f'тег записан не до ордера: {events}'
    )
    db.close()


# ── (в) импорт closed-pnl предпочитает тег ─────────────────────────────

def _closed_trade(sym, entry, exit_price, pnl, side='Sell'):
    """Сделка из closed-pnl с «мусорным» hold: createdTime ≈ updatedTime."""
    closed_ms = 1_700_000_000_000
    return {
        'symbol': sym, 'side': side, 'qty': '10',
        'avgEntryPrice': str(entry), 'avgExitPrice': str(exit_price),
        'closedPnl': str(pnl), 'openFee': '0.01', 'closeFee': '0.01',
        'leverage': '5', 'orderId': f'ord-{sym}-{int(exit_price * 100)}',
        'createdTime': str(closed_ms - 5),
        'updatedTime': str(closed_ms),
    }


@pytest.fixture
def harness(tmp_path, monkeypatch):
    db = StateDB(path=str(tmp_path / 'state.db'))
    monkeypatch.setattr(ma, 'sync_db', db)
    monkeypatch.setattr(ma, 'record_alert', lambda *a, **kw: None)

    import bybit_ws.manual_positions as mp
    monkeypatch.setattr(mp, 'is_manual_position', lambda sym: False)

    import bybit_ws.journal.self_learn as sl
    for name in ('record_exit', 'record_trade_result', 'match_canary_entry',
                 'record_canary_result', 'on_trade_closed'):
        monkeypatch.setattr(sl, name, lambda *a, **kw: None, raising=False)
    return db, tmp_path


def test_import_prefers_exit_tag(harness, monkeypatch):
    """Свежий тег time-exit перебивает классификацию по цене выхода."""
    db, tmp = harness
    # SL/TP у позиции есть, цена далеко от них → без тега был бы 'NO_MATCH'.
    db.save_positions({'ONDOUSDT': {'side': 'Buy', 'entry': 0.1500,
                                    'stopLoss': 0.1375, 'takeProfit': 0.1800}})
    db.set_kv('exit_tag:ONDOUSDT:Buy', {'reason': 'Time', 'ts': int(time.time())})

    import bybit_ws.api as api_mod
    monkeypatch.setattr(api_mod, 'bybit',
                        lambda *a, **kw: {'retCode': 0,
                                          'result': {'list': [_closed_trade(
                                              'ONDOUSDT', 0.1500, 0.1489, -1.0)]}})
    assert ma._import_bybit_trades(tmp) == 1

    row = db.conn.execute('SELECT exit_reason FROM trade_history').fetchone()
    assert row[0] == 'Time', f'exit_reason={row[0]!r}, ожидали Time по тегу'
    # Тег израсходован (pop): повторный импорт не должен брать его снова.
    assert db.get_kv('exit_tag:ONDOUSDT:Buy') is None
    db.close()
