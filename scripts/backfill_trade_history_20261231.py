"""Разовый бэкфилл trade_history после фикса 31.12.2026 (закрытие дублей).

Что делает:
1. Открытые строки (`closed_at IS NULL`), чей символ БОЛЬШЕ не держится на
   бирже и по которым уже есть закрытые строки, УДАЛЯЕТ: это дубли записей
   входа, чьё закрытие уже легло отдельной строкой (новая логика закрывает
   ту же строку через UPDATE). Удалённые строки сохраняются в JSON рядом с
   БД (`backfill_deleted_<ts>.json`) — на случай разбора.
2. Строки со `strategy='unknown'`, по которым находится ордер входа,
   переатрибутирует по префиксу orderLinkId.

Запуск:
    python3 scripts/backfill_trade_history_20261231.py --dry-run
    python3 scripts/backfill_trade_history_20261231.py --apply
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bybit_ws.constants import DATA_DIR

DB = Path(DATA_DIR) / 'state.db'


def _conn():
    con = sqlite3.connect(f'file:{DB}', uri=True, timeout=10.0)
    con.execute('PRAGMA busy_timeout=10000')
    return con


def live_symbols() -> set:
    """Символы, реально открытые на бирже (для решения «позиция ещё жива»)."""
    from bybit_ws.api import fetch_positions
    try:
        return set((fetch_positions() or {}).keys())
    except Exception as e:
        print(f'⚠️ positions недоступны ({type(e).__name__}: {e}) — считаем, что открытых нет')
        return set()


def plan_backfill(con, live: set) -> list:
    """Список (open_id, symbol, closed_at, exit_price) — фантомные дубли."""
    rows = con.execute(
        "SELECT id, symbol, entry_at FROM trade_history "
        "WHERE closed_at IS NULL ORDER BY id").fetchall()
    out = []
    for _id, sym, entry_at in rows:
        if sym in live:
            continue
        last = con.execute(
            "SELECT closed_at, exit_price FROM trade_history "
            "WHERE symbol=? AND closed_at IS NOT NULL AND closed_at > ? "
            "ORDER BY closed_at DESC LIMIT 1", (sym, entry_at or 0)).fetchone()
        if not last:
            continue
        out.append((_id, sym, int(last[0]), float(last[1] or 0)))
    return out


def plan_strategy(con) -> list:
    """Список (id, symbol, strategy) для переатрибуции 'unknown'."""
    from bybit_ws.manual_positions import entry_origin, strategy_by_link
    rows = con.execute(
        "SELECT id, symbol, entry_at FROM trade_history "
        "WHERE strategy='unknown' AND closed_at IS NOT NULL").fetchall()
    out = []
    for _id, sym, entry_at in rows:
        try:
            _origin, link = entry_origin(sym, int(entry_at or 0) * 1000 or None)
        except Exception as e:
            print(f'  #{_id} {sym}: атрибуция не получена ({type(e).__name__}: {e})')
            continue
        name = strategy_by_link(link)
        if name and name != 'unknown':
            out.append((_id, sym, name))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args()
    if not (a.apply or a.dry_run):
        ap.error('укажи --dry-run или --apply')

    live = live_symbols()
    print(f'живых позиций на бирже: {len(live)} {sorted(live)}')
    con = _conn()
    ghosts = plan_backfill(con, live)
    strat = plan_strategy(con)
    print(f'\nфантомных открытых строк к закрытию: {len(ghosts)}')
    for g in ghosts:
        print(f'  #{g[0]} {g[1]} closed_at={g[2]} exit={g[3]}')
    print(f'\nстрок с strategy=unknown к переатрибуции: {len(strat)}')
    for s in strat:
        print(f'  #{s[0]} {s[1]} → {s[2]}')

    if a.dry_run:
        print('\n(dry-run: ничего не записано)')
        con.close()
        return 0

    dump = Path(DB).parent / f'backfill_deleted_{int(time.time())}.json'
    deleted = []
    for _id, sym, closed_at, exit_price in ghosts:
        row = con.execute("SELECT * FROM trade_history WHERE id=?", (_id,)).fetchone()
        if row is not None:
            cols = [d[1] for d in con.execute("PRAGMA table_info(trade_history)")]
            deleted.append(dict(zip(cols, row)))
        con.execute("DELETE FROM trade_history WHERE id=? AND closed_at IS NULL", (_id,))
    if deleted:
        dump.write_text(json.dumps(deleted, ensure_ascii=False, indent=2))
        print(f'удалённые строки сохранены: {dump}')
    for _id, sym, name in strat:
        con.execute("UPDATE trade_history SET strategy=? WHERE id=?", (name, _id))
    con.commit()
    print(f'\n✅ применено: удалено дублей {len(ghosts)}, переатрибутировано {len(strat)}')
    con.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
