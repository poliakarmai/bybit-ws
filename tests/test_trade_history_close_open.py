"""Закрытие открытой строки trade_history вместо вставки дубля (31.12.2026).

Дефект (31.12): максимум-холдинговые закрытия приходили из closed-pnl с
`createdTime ≈ updatedTime` (Bybit пишет время создания записи, а не входа).
Итог: hold_hours ≈ 5e-07 (мусор), entry_at == closed_at, а окно атрибуции
искало ордер входа рядом с закрытием → `strategy='unknown'`. Плюс каждая
закрытая позиция оставляла свою открытую строку (`record_entry`) навсегда —
28 фантомных open-строк.

Проверяем:
1. мусорный createdTime → entry_at и hold_hours берутся из нашей открытой строки;
2. полное закрытие → UPDATE открытой строки, вторая строка не появляется;
3. частичное закрытие (qty < size входа) → отдельная строка, открытая остаётся;
4. `strategy` не остаётся 'unknown', если в открытой строке есть имя механизма.
"""
import time

import pytest

import bybit_ws.main_async as ma
from bybit_ws.state_db import StateDB


@pytest.fixture()
def harness(tmp_path, monkeypatch):
    db = StateDB(path=str(tmp_path / 'state.db'))
    monkeypatch.setattr(ma, 'sync_db', db)
    monkeypatch.setattr(ma, 'record_alert', lambda *a, **kw: None)

    import bybit_ws.manual_positions as mp
    monkeypatch.setattr(mp, 'is_manual_position', lambda sym, include_closed=False: False)
    # ордер входа не найден (истории нет / окно не покрыло) → атрибуция 'unknown'
    monkeypatch.setattr(mp, 'entry_origin', lambda sym, since_ms=None: (None, None))

    import bybit_ws.journal.self_learn as sl
    for name in ('record_exit', 'record_trade_result', 'match_canary_entry',
                 'record_canary_result', 'on_trade_closed'):
        monkeypatch.setattr(sl, name, lambda *a, **kw: None, raising=False)
    return db, tmp_path


def _closed(sym, entry, exit_price, pnl, qty, age_h=30.0, garbage_ts=True):
    """Запись closed-pnl. garbage_ts=True — createdTime ≈ updatedTime."""
    closed_ms = 1_798_700_000_000
    created = closed_ms - (5 if garbage_ts else int(age_h * 3600 * 1000))
    return {
        'symbol': sym, 'side': 'Sell', 'qty': str(qty),
        'avgEntryPrice': str(entry), 'avgExitPrice': str(exit_price),
        'closedPnl': str(pnl), 'openFee': '0.01', 'closeFee': '0.02',
        'leverage': '10', 'orderId': f'ord-{sym}-{closed_ms}',
        'createdTime': str(created), 'updatedTime': str(closed_ms),
    }


def _run_import(monkeypatch, data_dir, trades):
    import bybit_ws.api as api_mod
    monkeypatch.setattr(api_mod, 'bybit',
                        lambda *a, **kw: {'retCode': 0, 'result': {'list': trades}})
    return ma._import_bybit_trades(data_dir)


def _rows(db):
    return db.conn.execute(
        'SELECT id, symbol, strategy, size, pnl, hold_hours, closed_at, entry_at, '
        'exit_reason FROM trade_history ORDER BY id').fetchall()


def test_garbage_created_time_uses_open_row_entry_at(harness, monkeypatch):
    """createdTime≈updatedTime → hold_hours из entry_at открытой строки, не 5e-07."""
    db, tmp = harness
    # entry_at считаем от момента закрытия из closed-pnl (1_798_700_000с)
    entry_at = 1_798_700_000 - 30 * 3600
    db.add_trade('APTUSDT', 'Buy', 'bollinger_grid', 0.323, 0, 322.29, 0,
                 entry_at=entry_at, closed_at=None)

    assert _run_import(monkeypatch, tmp, [_closed('APTUSDT', 0.323, 0.3374, 4.39, 322.29)]) == 1

    rows = _rows(db)
    assert len(rows) == 1, f'ожидали одну строку, получили {len(rows)}'
    _id, _sym, strategy, _size, pnl, hold_h, closed_at, _ea, exit_reason = rows[0]
    assert hold_h == pytest.approx(30.0, abs=0.1)
    assert closed_at == 1_798_700_000      # момент закрытия из closed-pnl, не «сейчас»
    assert strategy == 'bollinger_grid'    # фолбэк из открытой строки, не 'unknown'
    assert pnl == pytest.approx(4.39)
    assert exit_reason is not None
    db.close()


def test_full_close_updates_open_row_instead_of_duplicate(harness, monkeypatch):
    """Полное закрытие: одна строка (UPDATE), без фантомной открытой."""
    db, tmp = harness
    db.add_trade('XLMUSDT', 'Buy', 'bollinger_grid', 0.11, 0, 454.0, 0,
                 entry_at=int(time.time()) - 6 * 3600, closed_at=None)

    assert _run_import(monkeypatch, tmp, [_closed('XLMUSDT', 0.11, 0.1088, -0.61, 454.0)]) == 1

    rows = _rows(db)
    assert len(rows) == 1
    assert rows[0][6] is not None, 'строка должна быть закрыта (closed_at)'
    open_left = db.conn.execute(
        'SELECT COUNT(*) FROM trade_history WHERE closed_at IS NULL').fetchone()[0]
    assert open_left == 0, f'фантомных открытых строк: {open_left}'
    db.close()


def test_partial_close_inserts_separate_row(harness, monkeypatch):
    """Частичное закрытие: остаток позиции жив → открытая строка остаётся."""
    db, tmp = harness
    db.add_trade('HYPEUSDT', 'Buy', 'bollinger_grid', 64.132, 0, 0.38, 0,
                 entry_at=int(time.time()) - 10 * 3600, closed_at=None)

    assert _run_import(monkeypatch, tmp, [_closed('HYPEUSDT', 64.132, 65.223, 0.157, 0.15)]) == 1

    rows = _rows(db)
    assert len(rows) == 2, 'частичное закрытие — отдельная строка + открытая запись входа'
    open_rows = [r for r in rows if r[6] is None]
    assert len(open_rows) == 1
    assert open_rows[0][3] == pytest.approx(0.38)   # размер входа не тронут
    db.close()


def test_strategy_from_link_wins_over_open_row(harness, monkeypatch):
    """Если префикс ордера распознан — он главнее имени в открытой строке."""
    db, tmp = harness
    db.add_trade('ONDOUSDT', 'Buy', 'bollinger_grid', 0.1463, 0, 341.0, 0,
                 entry_at=int(time.time()) - 6 * 3600, closed_at=None)

    import bybit_ws.manual_positions as mp
    monkeypatch.setattr(mp, 'entry_origin',
                        lambda sym, since_ms=None: ('auto', 'ae_ondousdt_1798693753'))

    assert _run_import(monkeypatch, tmp, [_closed('ONDOUSDT', 0.1463, 0.1434, -1.05, 341.0)]) == 1

    rows = _rows(db)
    assert len(rows) == 1
    assert rows[0][2] == 'auto_entry'
    db.close()
