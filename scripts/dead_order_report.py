#!/usr/bin/env python3
"""Dead-order report: analyzes live AE limit orders for entry quality.

Reports:
- TTL expiry status (older than 2h for ae_ orders)
- Deviation bands (<3%, 3–10%, >10% from market)
- Repeated reposts of same symbol at near-identical price
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bybit_ws.api import bybit  # noqa: E402

TTL_SECONDS = 7200  # 2h for ae_ entries
PRICE_TOLERANCE_PCT = 0.5  # prices within 0.5% are "same"


def classify_order(order: dict, now: float | None = None) -> dict:
    created_ms = int(order.get('createdTime') or 0)
    if not created_ms:
        return {'ttl_expired': False}
    created = created_ms / 1000
    now = now or dt.datetime.now(dt.timezone.utc).timestamp()
    age = now - created
    ttl_expired = age > TTL_SECONDS
    return {'ttl_expired': ttl_expired,
            'age_s': int(age),
            'reason': 'older than TTL' if ttl_expired else 'still live'}


def classify_deviation(order: dict, market_price: float) -> dict:
    px = float(order.get('price') or 0) or float(order.get('entry_price') or 0)
    sym = order.get('symbol', '')
    if not px or not market_price:
        return {'deviation_pct': 0.0, 'band': 'unknown'}
    dev = (px - market_price) / market_price * 100
    if abs(dev) < 3:
        band = '<3%'
    elif abs(dev) < 10:
        band = '3–10%'
    else:
        band = '>10%'
    return {'deviation_pct': round(dev, 2), 'band': band}


def detect_repeated_repost(orders: list[dict], price_tolerance_pct: float = PRICE_TOLERANCE_PCT) -> list[dict]:
    by_sym = defaultdict(list)
    for o in orders:
        sym = o.get('symbol', '')
        px = float(o.get('price') or 0)
        by_sym[sym].append({'price': px, 'link': o.get('orderLinkId', ''),
                            'ts': int(o.get('createdTime', '0'))})
    result = []
    for sym, entries in by_sym.items():
        # group entries with similar prices
        price_groups = defaultdict(list)
        for e in entries:
            key = round(e['price'] / max(price_tolerance_pct / 100 * e['price'], 0.0001))
            price_groups[key].append(e)
        for key, group in price_groups.items():
            if len(group) >= 3:
                result.append({
                    'symbol': sym,
                    'price': group[0]['price'],
                    'repost_count': len(group),
                    'links': [e['link'] for e in sorted(group, key=lambda x: -x['ts'])],
                })
    return result


def build_report(live_orders: list[dict], market_prices: dict,
                 historical_fills: dict | None = None,
                 now: float | None = None):
    now = now or dt.datetime.now(dt.timezone.utc).timestamp()
    live_ae = [o for o in live_orders
               if (o.get('orderLinkId') or '').startswith('ae_')]
    classified = []
    for o in live_ae:
        ttl = classify_order(o, now)
        sym = o.get('symbol', '')
        dev = classify_deviation(o, market_prices.get(sym, 0))
        entry = {'symbol': sym, 'qty': o.get('qty'), 'price': o.get('price'),
                  'orderLinkId': o.get('orderLinkId'), 'createdTime': o.get('createdTime'),
                  'ttl_expired': ttl['ttl_expired'], 'age_s': ttl.get('age_s', 0),
                  'deviation_pct': dev['deviation_pct'], 'band': dev['band']}
        classified.append(entry)
    repeated = detect_repeated_repost(live_ae)
    by_band = defaultdict(int)
    for c in classified:
        by_band[c['band']] += 1
    return {
        'live_orders': classified,
        'repeated_reposts': repeated,
        'summary': {
            'total_live_ae': len(live_ae),
            'ttl_expired': sum(1 for c in classified if c['ttl_expired']),
            'by_band': dict(by_band),
        },
    }


def fetch_live_orders():
    r = bybit('GET', '/v5/order/realtime?category=linear&settleCoin=USDT&limit=50')
    if not isinstance(r, dict) or r.get('retCode') != 0:
        return []
    return (r.get('result') or {}).get('list') or []


def fetch_tickers():
    r = bybit('GET', '/v5/market/tickers?category=linear')
    if not isinstance(r, dict) or r.get('retCode') != 0:
        return {}
    return {t.get('symbol'): float(t.get('lastPrice') or 0)
            for t in (r.get('result') or {}).get('list') or []}


def render_report(report: dict) -> str:
    lines = []
    lines.append(f"total_live_ae={report['summary']['total_live_ae']}")
    lines.append(f"ttl_expired={report['summary']['ttl_expired']}")
    bands = ' '.join(f"{k}={v}" for k, v in report['summary']['by_band'].items())
    lines.append(f"bands {bands}")
    lines.append('orders')
    for o in report['live_orders']:
        lines.append(f"  {o['symbol']} px={o['price']} qty={o['qty']} dev={o['deviation_pct']:+.2f}% "
                     f"band={o['band']} ttl_expired={o['ttl_expired']} age_s={o['age_s']}")
    if report['repeated_reposts']:
        lines.append('repeated_reposts')
        for r in report['repeated_reposts']:
            lines.append(f"  {r['symbol']} x{r['repost_count']} @ {r['price']} links={r['links']}")
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--hours', type=int, default=24)
    args = ap.parse_args(argv)

    live = fetch_live_orders()
    tickers = fetch_tickers()
    report = build_report(live, tickers)
    print(render_report(report))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())