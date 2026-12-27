#!/usr/bin/env python3
"""Gate explainer: one-symbol snapshot of all gate inputs and verdict.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bybit_ws.constants import DATA_DIR  # noqa: E402
from bybit_ws.api import bybit  # noqa: E402


def explain(symbol: str):
    lines = [f'symbol={symbol}']
    # ticker
    t = bybit('GET', f'/v5/market/tickers?category=linear&symbol={symbol}')
    ticker = ((t.get('result') or {}).get('list') or [{}])[0] if isinstance(t, dict) else {}
    lines.append(f'last_price={ticker.get("lastPrice")}')
    lines.append(f'funding_rate={ticker.get("fundingRate")}')
    # positions
    p = bybit('GET', f'/v5/position/list?category=linear&symbol={symbol}')
    pos = ((p.get('result') or {}).get('list') or [{}])[0] if isinstance(p, dict) else {}
    size = float(pos.get('size') or 0)
    lines.append(f'position_side={pos.get("side")} size={size} upnl={pos.get("unrealisedPnl")}')
    # orders
    o = bybit('GET', f'/v5/order/realtime?category=linear&symbol={symbol}&limit=10')
    orders = ((o.get('result') or {}).get('list') or []) if isinstance(o, dict) else []
    lines.append(f'orders_realtime={len(orders)}')
    for oo in orders:
        lines.append(f'  order {oo.get("side")} {oo.get("orderStatus")} qty={oo.get("qty")} px={oo.get("price")} link={oo.get("orderLinkId")}')
    return '\n'.join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('symbol')
    args = ap.parse_args(argv)
    print(explain(args.symbol.upper()))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())