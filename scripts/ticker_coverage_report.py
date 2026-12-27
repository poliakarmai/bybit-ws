#!/usr/bin/env python3
"""Ticker coverage: universe → CLI-covered → API-filled gaps.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bybit_ws.api import bybit  # noqa: E402


def get_universe():
    from bybit_ws.universe import scan_universe
    return list(scan_universe())


def main():
    universe = get_universe()
    r = bybit('GET', '/v5/market/tickers?category=linear')
    if not isinstance(r, dict) or r.get('retCode') != 0:
        print(f'API error: {r}')
        return 1
    exchange = {(t.get('symbol') or '') for t in (r.get('result') or {}).get('list') or []}
    covered = {s for s in universe if s in exchange}
    missing = {s for s in universe if s not in exchange}
    print(f'universe={len(universe)} covered={len(covered)} missing={len(missing)}')
    for sym in sorted(missing):
        print(f'  missing: {sym}')
    for sym in sorted(covered):
        print(f'  covered: {sym}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())