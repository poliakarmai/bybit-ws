#!/usr/bin/env python3
"""Reconcile exchange trade truth against local state.db (read-only).

Classes:
- exchange_only
- db_only
- attribution_mismatch
- open_row_without_position

Also prints execution-row count for the same window so operator sees whether exchange
activity exists even when `closed-pnl` is sparse.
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

from bybit_ws.state_db import DB_PATH  # noqa: E402


PAGES_LIMIT = 50
TIME_SLOP_S = 6 * 3600
PNL_TOL = 1e-6


def _f(v) -> float:
    return float(v or 0)


def _i(v) -> int:
    return int(float(v or 0))


def normalize_exchange_closed(rows):
    out = []
    for row in rows:
        out.append({
            'symbol': str(row.get('symbol') or ''),
            'closed_at': _i(row.get('updatedTime')) // 1000,
            'pnl': _f(row.get('closedPnl')),
            'side': str(row.get('side') or ''),
        })
    return out


def normalize_db_closed(rows):
    out = []
    for row in rows:
        out.append({
            'symbol': str(row.get('symbol') or ''),
            'closed_at': _i(row.get('closed_at')),
            'pnl': _f(row.get('pnl')),
            'side': str(row.get('side') or ''),
            'strategy': row.get('strategy'),
            'manual': int(row.get('manual') or 0),
        })
    return out


def classify_reconciliation(exchange_closed, db_rows, open_rows, live_positions,
                            time_slop_s: int = TIME_SLOP_S, pnl_tol: float = PNL_TOL):
    ex_rows = normalize_exchange_closed(exchange_closed)
    db_closed = normalize_db_closed(db_rows)
    unmatched_db = set(range(len(db_closed)))
    exchange_only = []
    attribution_mismatch = []

    for ex in ex_rows:
        candidates = [
            i for i in unmatched_db
            if db_closed[i]['symbol'] == ex['symbol']
            and abs(db_closed[i]['closed_at'] - ex['closed_at']) <= time_slop_s
        ]
        if not candidates:
            exchange_only.append(ex)
            continue
        best = min(candidates, key=lambda i: (
            abs(db_closed[i]['closed_at'] - ex['closed_at']),
            abs(db_closed[i]['pnl'] - ex['pnl']),
        ))
        unmatched_db.remove(best)
        db = db_closed[best]
        pnl_delta = abs(db['pnl'] - ex['pnl'])
        sign_flip = (db['pnl'] > 0 > ex['pnl']) or (db['pnl'] < 0 < ex['pnl'])
        if pnl_delta > pnl_tol or sign_flip:
            attribution_mismatch.append({'exchange': ex, 'db': db, 'pnl_delta': round(db['pnl'] - ex['pnl'], 8)})

    db_only = [db_closed[i] for i in sorted(unmatched_db)]
    live_symbols = {
        str(p.get('symbol') or '')
        for p in live_positions
        if abs(_f(p.get('size'))) > 0
    }
    open_row_without_position = [
        row for row in open_rows
        if str(row.get('symbol') or '') not in live_symbols
    ]
    return {
        'counts': {
            'exchange_only': len(exchange_only),
            'db_only': len(db_only),
            'attribution_mismatch': len(attribution_mismatch),
            'open_row_without_position': len(open_row_without_position),
        },
        'exchange_only': exchange_only,
        'db_only': db_only,
        'attribution_mismatch': attribution_mismatch,
        'open_row_without_position': open_row_without_position,
    }


def read_db_rows(start: int, end: int, path: str = DB_PATH):
    conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
    dv1 = conn.execute('PRAGMA data_version').fetchone()[0]
    closed_rows = [
        {
            'symbol': r[0], 'side': r[1], 'pnl': r[2], 'entry_at': r[3],
            'closed_at': r[4], 'strategy': r[5], 'manual': r[6],
        }
        for r in conn.execute(
            'SELECT symbol, side, pnl, entry_at, closed_at, strategy, COALESCE(manual,0) '
            'FROM trade_history WHERE closed_at >= ? AND closed_at < ?', (start, end)
        )
    ]
    open_rows = [
        {
            'symbol': r[0], 'side': r[1], 'entry_at': r[2],
            'strategy': r[3], 'manual': r[4],
        }
        for r in conn.execute(
            'SELECT symbol, side, entry_at, strategy, COALESCE(manual,0) '
            'FROM trade_history WHERE closed_at IS NULL'
        )
    ]
    dv2 = conn.execute('PRAGMA data_version').fetchone()[0]
    total_changes = conn.total_changes
    conn.close()
    return {
        'closed_rows': closed_rows,
        'open_rows': open_rows,
        'ro': {
            'data_version_before': dv1,
            'data_version_after': dv2,
            'total_changes': total_changes,
        },
    }


def _iter_paged(path: str, start_ms: int, end_ms: int, bybit):
    cursor = ''
    while True:
        q = f'{path}?category=linear&startTime={start_ms}&endTime={end_ms}&limit={PAGES_LIMIT}'
        if cursor:
            q += f'&cursor={cursor}'
        res = bybit('GET', q)
        if not isinstance(res, dict) or res.get('retCode') != 0:
            raise RuntimeError(f'Bybit API error for {path}: {res}')
        result = res.get('result') or {}
        rows = result.get('list') or []
        for row in rows:
            yield row
        cursor = result.get('nextPageCursor') or ''
        if not cursor or not rows:
            break


def fetch_exchange_rows(start: int, end: int):
    from bybit_ws.api import bybit
    start_ms, end_ms = start * 1000, end * 1000
    closed = list(_iter_paged('/v5/position/closed-pnl', start_ms, end_ms, bybit))
    exec_rows = list(_iter_paged('/v5/execution/list', start_ms, end_ms, bybit))
    pos = bybit('GET', '/v5/position/list?category=linear&settleCoin=USDT')
    positions = (pos.get('result') or {}).get('list') or [] if isinstance(pos, dict) and pos.get('retCode') == 0 else []
    return {'closed_rows': closed, 'execution_rows': exec_rows, 'live_positions': positions}


def render_report(result: dict, hours: int) -> str:
    lines = []
    lines.append(f'window_hours={hours}')
    lines.append('counts ' + ' '.join(f'{k}={v}' for k, v in result['counts'].items()))
    lines.append(f"exchange_closed_rows={len(result['exchange_closed_rows'])} execution_rows={len(result['execution_rows'])} db_closed_rows={len(result['db_closed_rows'])} db_open_rows={len(result['open_rows'])}")
    lines.append(f"db_read_only total_changes={result['db_read_only']['total_changes']} data_version={result['db_read_only']['data_version_before']}->{result['db_read_only']['data_version_after']}")
    for bucket in ('exchange_only', 'db_only', 'attribution_mismatch', 'open_row_without_position'):
        rows = result[bucket]
        if not rows:
            continue
        lines.append(bucket)
        for row in rows[:10]:
            lines.append('  ' + json.dumps(row, ensure_ascii=False, sort_keys=True))
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--hours', type=int, default=24 * 7)
    ap.add_argument('--db', default=DB_PATH)
    args = ap.parse_args(argv)
    now = int(dt.datetime.now(dt.timezone.utc).timestamp())
    start = now - args.hours * 3600
    exchange = fetch_exchange_rows(start, now)
    db = read_db_rows(start, now, path=args.db)
    classified = classify_reconciliation(
        exchange['closed_rows'], db['closed_rows'], db['open_rows'], exchange['live_positions']
    )
    classified.update({
        'exchange_closed_rows': exchange['closed_rows'],
        'execution_rows': exchange['execution_rows'],
        'db_closed_rows': db['closed_rows'],
        'open_rows': db['open_rows'],
        'db_read_only': db['ro'],
    })
    print(render_report(classified, args.hours))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
