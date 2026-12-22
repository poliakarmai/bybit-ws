"""Страж: pytest не пишет в БОЕВУЮ state.db.

Дефект (замерено 18.12.2026): прогон tests/test_gate_integration.py добавлял в
боевую trade_history ровно 7 строк с closed_at IS NULL — «фантомные открытые
позиции» (SOLUSDT / bollinger_grid / entry_price=0.745). Причина: фикстура `scan`
проходит ПОЛНЫЙ успешный путь auto_entry_scan, place_order — заглушка
({'retCode': 0}), log_event замолчал, а модульный синглтон state_db.db не был
подменён, поэтому auto_entry.py:1323 `sync_db.record_entry(...)` писал по
боевому пути мимо tmp_path. Накоплено 224 такие строки (133 — цена 0.745).

Фикстура `scan` берётся из test_gate_integration как есть: страж обязан гонять
тот самый код, что гоняют остальные тесты, а не его копию. Импортированная
функция несёт маркер @pytest.fixture и регистрируется здесь как обычная фикстура.
"""
import os
import sqlite3
import sys

os.environ['BYBIT_LOG_SILENT'] = '1'
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_TESTS_DIR))   # repo root: пакет bybit_ws
sys.path.insert(0, _TESTS_DIR)                    # соседний тест-модуль

import pytest

from bybit_ws import constants

from test_gate_integration import scan  # noqa: F401  — фикстура, не тест

PROD_DB = os.path.join(constants.DATA_DIR, 'state.db')


def _stats():
    """(строк, max(id), открытых) в боевой trade_history — только чтение."""
    conn = sqlite3.connect(f'file:{PROD_DB}?mode=ro', uri=True)
    try:
        rows = conn.execute('SELECT COUNT(*) FROM trade_history').fetchone()[0]
        max_id = conn.execute('SELECT MAX(id) FROM trade_history').fetchone()[0]
        opened = conn.execute(
            'SELECT COUNT(*) FROM trade_history WHERE closed_at IS NULL').fetchone()[0]
    finally:
        conn.close()
    return {'rows': rows, 'max_id': max_id, 'open': opened}


def _footprint():
    """Байты state.db вместе с WAL: в WAL-режиме .db растёт только на checkpoint,
    свежие строки живут в -wal, поэтому одного getsize(файла) недостаточно."""
    total = 0
    for suffix in ('', '-wal', '-shm'):
        path = PROD_DB + suffix
        if os.path.exists(path):
            total += os.path.getsize(path)
    return total


def _new_rows(max_id):
    """id, symbol, strategy, entry_price у строк, появившихся после max_id."""
    conn = sqlite3.connect(f'file:{PROD_DB}?mode=ro', uri=True)
    try:
        return conn.execute(
            'SELECT id, symbol, strategy, entry_price FROM trade_history '
            'WHERE id > ? ORDER BY id', (max_id or 0,)).fetchall()
    finally:
        conn.close()


@pytest.fixture()
def prod_db():
    """Боевой state.db как объект охраны. В CI файла может не быть — skip."""
    if not os.path.exists(PROD_DB):
        pytest.skip(f'боевой state.db отсутствует: {PROD_DB}')
    return PROD_DB


def test_auto_entry_scan_does_not_write_prod_db(prod_db, scan):
    """Полный успешный путь входа не должен оставить следа в боевой БД."""
    before, size_before = _stats(), _footprint()

    scan.ae.auto_entry_scan({})

    after, size_after = _stats(), _footprint()
    leaked = _new_rows(before['max_id'])
    assert not leaked, (
        'auto_entry_scan пишет в боевую state.db мимо tmp_path; '
        f'новые строки trade_history: {leaked}'
    )
    assert after == before, f'боевая trade_history выросла: {before} → {after}'
    assert size_after == size_before, (
        f'боевая state.db выросла: {size_before} → {size_after} байт (+WAL)'
    )


def test_scan_fixture_uses_temporary_state_db(scan):
    """Позитивный контроль: синглтон, до которого дотянется auto_entry, — в tmp."""
    from bybit_ws import state_db

    path = os.path.abspath(state_db.db.path)
    assert path.startswith(os.path.abspath(str(scan.tmp_path))), (
        f'state_db.db указывает на {path}, а не на tmp_path {scan.tmp_path} — '
        'фикстура scan не изолирует БД'
    )

PROD_PENDING = os.path.join(constants.DATA_DIR, 'pending_entries.json')


def _pending_state():
    """Содержимое боевого pending-файла (None, если не существует)."""
    if not os.path.exists(PROD_PENDING):
        return None
    with open(PROD_PENDING, 'rb') as f:
        return f.read()


def test_auto_entry_scan_does_not_write_prod_pending(prod_db, scan):
    """Постановка лимитки не должна писать боевой pending_entries.json.

    Дефект 22.12.2026: успешный путь auto_entry_scan (place_order — заглушка)
    записал в боевой pending_entries.json две фикстурные записи SOLUSDT @0.745 —
    там же, где теперь лежит учёт входа по факту исполнения.
    """
    before = _pending_state()
    scan.ae.auto_entry_scan({})
    after = _pending_state()
    assert after == before, (
        'auto_entry_scan пишет в боевой pending_entries.json мимо tmp_path: '
        f'{after!r:.200}'
    )


def test_scan_fixture_uses_temporary_pending(scan):
    """Позитивный контроль: pending-путь у фикстуры scan — в tmp_path."""
    assert os.path.abspath(scan.ae.PENDING_ENTRIES).startswith(
        os.path.abspath(str(scan.tmp_path))), (
        f'PENDING_ENTRIES={scan.ae.PENDING_ENTRIES} не в tmp_path — фикстура не изолирует pending'
    )
