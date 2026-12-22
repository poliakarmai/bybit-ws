"""Учёт входа: trade_history и дневной счётчик — только по факту исполнения.

Инцидент 22.12.2026: 12 PostOnly-лимиток за 1.5 суток, 0 исполнений, но каждая
постановка писала строку в trade_history и крутила `_daily_entries` → 6/6
дневного лимита → 42 строки «⛔ DAILY LIMIT» и торговля встала на нуле.
Плюс ONDO 00:01:04 пришёл с retCode 0 и тут же был отбит биржей
(`EC_PostOnlyWillTakeLiquidity`) — записался как «Авто-вход».

Контракт:
- постановка пишет только pending (add_pending_entry), не в БД;
- settle_pending_entries(): fill → строка входа + счётчик, cancel → мимо;
- order_rejected(): Cancelled+cumExecQty=0 или rejectReason → True.

Запуск: python3 -m pytest tests/test_entry_accounting.py -q
"""
import os
import sys
from pathlib import Path

os.environ.setdefault('BYBIT_LOG_SILENT', '1')
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest


@pytest.fixture()
def ae(tmp_path, monkeypatch):
    auto_entry = pytest.importorskip('bybit_ws.auto_entry')
    state_db = pytest.importorskip('bybit_ws.state_db')
    pend = tmp_path / 'pending_entries.json'
    monkeypatch.setattr(auto_entry, 'PENDING_ENTRIES', str(pend))
    db = state_db.StateDB(str(tmp_path / 'state.db'))
    _ = db.conn
    monkeypatch.setattr(state_db, 'db', db)
    monkeypatch.setattr(auto_entry, '_daily_entries', {'date': 'test', 'count': 0})
    yield auto_entry, db, pend
    db.close()


def _pending(sym, ts=1_700_000_000.0):
    return {
        'symbol': sym, 'side': 'Buy', 'strategy': 'bollinger_grid',
        'price': 2.1, 'qty': 23.7, 'bb_pct': 17.0, 'rsi': 45.0,
        'entry_reason': 'score=32/55 BB=17%', 'score': 32.0, 'min_score': 55.0,
        'regime': 'HIGH_VOL', 'funding': 0.0001, 'confluence': 3,
        'leverage': 10, 'margin': 5.0, 'ts': ts,
    }


# ── order_rejected: тот самый ONDO-рекорд с биржи ──────────────

def test_order_rejected_flags_postonly_reject(ae):
    auto_entry, _, _ = ae
    ondo = {'orderStatus': 'Cancelled', 'cancelType': 'UNKNOWN',
            'rejectReason': 'EC_PostOnlyWillTakeLiquidity', 'cumExecQty': '0'}
    assert auto_entry.order_rejected(ondo) is True
    assert auto_entry.order_rejected({'orderStatus': 'Cancelled', 'cumExecQty': '0'}) is True


def test_order_rejected_survives_live_and_partial_fills(ae):
    auto_entry, _, _ = ae
    assert auto_entry.order_rejected({'orderStatus': 'New', 'cumExecQty': '0'}) is False
    # живой ордер Bybit отдаёт с rejectReason='EC_NoError' — это НЕ отказ
    # (22.12 04:21 эта строка заблокировала живой NEARUSDT-ордер)
    assert auto_entry.order_rejected(
        {'orderStatus': 'New', 'cumExecQty': '0', 'rejectReason': 'EC_NoError'}) is False
    assert auto_entry.order_rejected({'orderStatus': 'Filled', 'cumExecQty': '23.7'}) is False
    # частично исполнен и затем отменён — это состоявшийся вход, не отказ
    assert auto_entry.order_rejected({'orderStatus': 'Cancelled', 'cumExecQty': '5'}) is False
    # отмена по TTL без исполнения — не вход
    assert auto_entry.order_rejected(
        {'orderStatus': 'Cancelled', 'cumExecQty': '0', 'rejectReason': 'EC_NoError'}) is True
    assert auto_entry.order_rejected({}) is False


# ── settle_pending_entries: fill записывает, cancel — нет ──────

def test_settle_records_fill_and_drops_cancel(ae, monkeypatch):
    auto_entry, db, pend = ae
    auto_entry.add_pending_entry('ae_nearusdt_1', _pending('NEARUSDT'))
    auto_entry.add_pending_entry('ae_xlmusdt_1', _pending('XLMUSDT'))

    states = {
        'NEARUSDT': {'orderStatus': 'Filled', 'cumExecQty': '23.7', 'avgPrice': '2.104'},
        'XLMUSDT': {'orderStatus': 'Cancelled', 'cancelType': 'CancelByUser',
                    'cumExecQty': '0', 'avgPrice': ''},
    }
    monkeypatch.setattr(auto_entry, '_order_state',
                        lambda sym, order_id='', order_link_id='': states.get(sym, {}))

    msgs = auto_entry.settle_pending_entries(now_ts=1_700_001_000.0)
    rows = db.conn.execute(
        "SELECT symbol, entry_price, size, closed_at, entry_reason FROM trade_history").fetchall()
    assert len(rows) == 1, 'отменённая лимитка не должна попасть в trade_history'
    assert rows[0][0] == 'NEARUSDT'
    assert rows[0][1] == pytest.approx(2.104)
    assert rows[0][2] == pytest.approx(23.7)
    assert rows[0][3] is None
    assert 'score=32/55' in rows[0][4]
    assert auto_entry._daily_entries['count'] == 1, 'счётчик — по филлу, не по постановке'
    assert any('Вход подтверждён' in m for m in msgs)
    assert any('без исполнения' in m for m in msgs)
    assert auto_entry._load_pending_entries() == {}


def test_settle_keeps_live_order(ae, monkeypatch):
    auto_entry, db, _ = ae
    auto_entry.add_pending_entry('ae_nearusdt_2', _pending('NEARUSDT'))
    monkeypatch.setattr(auto_entry, '_order_state',
                        lambda sym, order_id='', order_link_id='': {
                            'orderStatus': 'New', 'cumExecQty': '0', 'avgPrice': ''})
    assert auto_entry.settle_pending_entries(now_ts=1_700_000_100.0) == []
    assert 'ae_nearusdt_2' in auto_entry._load_pending_entries()
    assert db.conn.execute("SELECT count(*) FROM trade_history").fetchone()[0] == 0
    assert auto_entry._daily_entries['count'] == 0


def test_settle_drops_stale_pending(ae, monkeypatch):
    auto_entry, _, _ = ae
    auto_entry.add_pending_entry('ae_nearusdt_3', _pending('NEARUSDT', ts=1_600_000_000.0))
    monkeypatch.setattr(auto_entry, '_order_state',
                        lambda sym, order_id='', order_link_id='': {})
    msgs = auto_entry.settle_pending_entries(now_ts=1_700_000_000.0)
    assert auto_entry._load_pending_entries() == {}
    assert any('старше 24ч' in m for m in msgs)


# ── структурный страж: запись входа только из settle ──────────

def test_trade_history_written_only_by_settle():
    src = (ROOT / 'auto_entry.py').read_text(encoding='utf-8')
    assert src.count('sync_db.record_entry(') == 1, 'вторая точка записи входа в auto_entry'
    i_settle = src.index('def settle_pending_entries')
    assert src.index('sync_db.record_entry(') > i_settle
    assert 'add_pending_entry(_entry_link' in src, 'постановка лимитки обязана писать pending'
