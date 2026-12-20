#!/usr/bin/env python3
"""Архивация эпохи журнала: trade_history → trade_history_archive.

Одноразовый скрипт «начать журнал с нуля» (20.12.2026): переносит все строки
trade_history в таблицу-архив той же схемы (+archived_at) и сбрасывает
состояние, привязанное к прошлой торговле.

Что НЕ трогается (иначе сломается):
  * trades.jsonl        — dedup-ключи импорта closed-pnl: без них импортёр
                          вернёт старые сделки из биржи обратно в журнал;
  * cooldown.json       — кулдауны входов по символам;
  * kv entry_diag/sltp  — диагностика входов, к новой эпохе не относится;
  * metrics.json        — дневные счётчики, сам обнуляется по дате.

Запуск:  python3 scripts/archive_journal_epoch.py
Бэкап БД делается до любых изменений: state.db.bak-epoch-<дата> + копия в archive/.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

DATA = Path.home() / '.local/share/bybit-ws'
DB = DATA / 'state.db'
STAMP = datetime.now(UTC).strftime('%Y%m%d')
ARCH = DATA / 'archive' / f'epoch1-{STAMP}'

# Файлы состояния self-learn/статистики, привязанные к прошлой торговле.
STATE_FILES = [
    'exit_stats.jsonl',
    'loss_streak.json',
    'bandit_arm_assignments.jsonl',
    'self_learn_state.json',
    'self_learn.jsonl',
]


def _backup() -> Path:
    bak = DATA / f'state.db.bak-epoch-{STAMP}'
    src = sqlite3.connect(f'file:{DB}?mode=ro', uri=True)
    dst = sqlite3.connect(str(bak))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    ARCH.mkdir(parents=True, exist_ok=True)
    shutil.copy2(bak, ARCH / f'state-epoch1-{STAMP}.db')
    return bak


def main() -> int:
    if not DB.exists():
        print(f'ERROR: нет БД {DB}')
        return 1

    con = sqlite3.connect(str(DB), timeout=30)
    con.execute('PRAGMA busy_timeout=30000')
    con.execute('PRAGMA journal_mode=WAL')

    n0, sum0 = con.execute(
        'SELECT COUNT(*), COALESCE(SUM(pnl), 0) FROM trade_history').fetchone()
    n_arch = con.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='trade_history_archive'"
    ).fetchone()[0]
    if n_arch:
        rows = con.execute('SELECT COUNT(*) FROM trade_history_archive').fetchone()[0]
        if rows:
            print(f'ABORT: trade_history_archive уже содержит {rows} строк — эпоха уже заархивирована')
            return 2
    if n0 == 0:
        print('ABORT: trade_history пуста — архивировать нечего')
        return 3

    bak = _backup()
    print(f'backup: {bak} ({bak.stat().st_size} байт) + {ARCH}/state-epoch1-{STAMP}.db')

    info = con.execute('PRAGMA table_info(trade_history)').fetchall()
    cols = [r[1] for r in info]
    col_defs = ', '.join(
        f'"{r[1]}" {r[2]}' + (' PRIMARY KEY' if r[5] else '') for r in info)
    cols_sql = ', '.join(f'"{c}"' for c in cols)

    ts = int(time.time())
    with con:  # одна транзакция: архив + очистка
        con.execute(f'CREATE TABLE IF NOT EXISTS trade_history_archive ({col_defs}, archived_at INTEGER)')
        con.execute(
            f'INSERT INTO trade_history_archive ({cols_sql}, archived_at) '
            f'SELECT {cols_sql}, ? FROM trade_history', (ts,))
        con.execute('DELETE FROM trade_history')

    n1, sum1 = con.execute(
        'SELECT COUNT(*), COALESCE(SUM(pnl), 0) FROM trade_history').fetchone()
    n2, sum2 = con.execute(
        'SELECT COUNT(*), COALESCE(SUM(pnl), 0) FROM trade_history_archive').fetchone()
    integrity = con.execute('PRAGMA integrity_check').fetchone()[0]
    print(f'ДО:    trade_history {n0} строк, Σ pnl {sum0:.2f}')
    print(f'ПОСЛЕ: trade_history {n1} строк, Σ pnl {sum1:.2f}')
    print(f'АРХИВ: trade_history_archive {n2} строк, Σ pnl {sum2:.2f}')
    print(f'integrity_check: {integrity}')
    ok = (n1 == 0 and n2 == n0 and abs(sum2 - sum0) < 0.01 and integrity == 'ok')

    # kv: journal_snapshot старой эпохи → файл в архив, ключ удаляем
    row = con.execute("SELECT value FROM kv_store WHERE key='journal_snapshot'").fetchone()
    if row:
        (ARCH / 'kv_journal_snapshot.json').write_text(row[0])
        con.execute("DELETE FROM kv_store WHERE key='journal_snapshot'")
        con.commit()
        print('kv journal_snapshot → archive/kv_journal_snapshot.json, ключ удалён')
    con.close()

    # файлы состояния self-learn → архив; loss_streak/self_learn_state — свежие
    moved = []
    for name in STATE_FILES:
        p = DATA / name
        if p.exists():
            shutil.move(str(p), str(ARCH / name))
            moved.append(name)
    print(f'перенесено в {ARCH}: {", ".join(moved) if moved else "—"}')

    (DATA / 'loss_streak.json').write_text(json.dumps({
        'consecutive_losses': 0, 'consecutive_wins': 0,
        'total_consecutive_runs': [], 'cooldown_until': None}, indent=2))
    now = time.time()
    (DATA / 'self_learn_state.json').write_text(json.dumps({
        'last_run_ts': now,
        'last_run_iso': datetime.fromtimestamp(now, UTC).isoformat()}))
    print('loss_streak.json и self_learn_state.json перезаписаны пустыми (эпоха 2)')
    print('OK' if ok else 'FAIL: счётчики не сошлись')
    return 0 if ok else 4


if __name__ == '__main__':
    raise SystemExit(main())
