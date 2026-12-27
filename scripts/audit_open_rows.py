#!/usr/bin/env python3
"""Audit open rows in trade_history: classify as matched, orphan, or fixture.

Read-only — never writes to DB.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bybit_ws.state_db import DB_PATH, StateDB  # noqa: E402

_total_changes_initial: int = 0


def classify_orphan(row: dict) -> dict | None:
    if row.get('closed_at') is not None:
        return None
    return {
        'kind': 'orphan',
        'symbol': row['symbol'],
        'side': row['side'],
        'entry_at': row['entry_at'],
        'strategy': row.get('strategy'),
        'id': row.get('id'),
    }


def fetch_live_positions():
    from bybit_ws.api import bybit
    r = bybit('GET', '/v5/position/list?category=linear&settleCoin=USDT')
    if not isinstance(r, dict) or r.get('retCode') != 0:
        return []
    return ((r.get('result') or {}).get('list') or [])


def build_report(open_rows, live_positions):
    live_symbols = {p['symbol'] for p in live_positions
                    if abs(float(p.get('size') or 0)) > 0}
    matched = []
    orphan = []
    for row in open_rows:
        out = classify_orphan(row)
        if out is None:
            continue
        if out['symbol'] in live_symbols:
            matched.append(out)
        else:
            orphan.append(out)
    return {
        'matched': {'count': len(matched),
                     'symbols': list(set(o['symbol'] for o in matched)),
                     'rows': matched},
        'orphan': {'count': len(orphan),
                   'symbols': list(set(o['symbol'] for o in orphan)),
                   'rows': orphan},
    }


def build_report_from_db(path: str = DB_PATH):
    global _total_changes_initial
    conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
    _total_changes_initial = conn.total_changes
    rows = [
        {'id': r[0], 'symbol': r[1], 'side': r[2], 'entry_at': r[3],
         'closed_at': r[4], 'strategy': r[5], 'manual': r[6] or 0}
        for r in conn.execute(
            'SELECT id, symbol, side, entry_at, closed_at, strategy, COALESCE(manual,0) '
            'FROM trade_history WHERE closed_at IS NULL'
        )
    ]
    conn.close()
    live = fetch_live_positions()
    return build_report(rows, live)


def render_report(report: dict) -> str:
    lines = []
    m, o = report['matched'], report['orphan']
    lines.append(f"matched={m['count']} symbols={','.join(m['symbols']) or '-'}")
    lines.append(f"orphan={o['count']} symbols={','.join(o['symbols']) or '-'}")
    if o['count']:
        lines.append('orphan_rows')
        for row in o['rows']:
            lines.append(f"  {row['symbol']} side={row['side']} entry_at={row['entry_at']} id={row['id']}")
    if m['count']:
        lines.append('matched_rows (open rows with live position)')
        for row in m['rows']:
            lines.append(f"  {row['symbol']} side={row['side']} entry_at={row['entry_at']} id={row['id']}")
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default=DB_PATH)
    args = ap.parse_args(argv)
    report = build_report_from_db(path=args.db)
    print(render_report(report))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())