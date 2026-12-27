#!/usr/bin/env python3
"""Fill funnel report for bybit-ws.

Counts the entry funnel over a time window:
- placed (`Авто-вход`)
- filled (`Вход подтверждён`)
- expired (`Авто-снятие`)
- cancelled without fill (`Лимитка ... снята без исполнения`)
- still live (`ae_` orders from `/v5/order/realtime`)

Main use: explain why the bot "trades" in logs but gets no fills on exchange.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bybit_ws import DATA_DIR  # noqa: E402

EVENTS_LOG = Path(DATA_DIR) / 'events.log'

_TS_RE = re.compile(r'^\[(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] ')
_PLACED_RE = re.compile(r'^\[(?P<ts>[^\]]+)\] Авто-вход (?P<sym>[A-Z0-9]+) @ \$(?P<price>[0-9.]+)')
_FILLED_RE = re.compile(r'^\[(?P<ts>[^\]]+)\] ✅ Вход подтверждён: (?P<sym>[A-Z0-9]+) (?P<qty>[0-9.]+) шт @ \$(?P<price>[0-9.]+) \((?P<link>[^)]+)\)')
_EXPIRED_RE = re.compile(r'^\[(?P<ts>[^\]]+)\] 🗑️ Авто-снятие: (?P<sym>[A-Z0-9]+) .*TTL (?P<ttl>[^ ]+)')
_CANCELLED_RE = re.compile(r'^\[(?P<ts>[^\]]+)\] ⚪ Лимитка (?P<sym>[A-Z0-9]+) снята без исполнения \((?P<reason>[^)]+)\)')


def parse_ts(value: str) -> dt.datetime:
    return dt.datetime.strptime(value, '%Y-%m-%d %H:%M:%S').replace(tzinfo=dt.timezone.utc)


def parse_event_line(line: str):
    if '⚠️ ENTRY:' in line:
        return None
    m = _PLACED_RE.match(line)
    if m:
        ts = parse_ts(m.group('ts'))
        return {
            'kind': 'placed', 'ts': ts, 'symbol': m.group('sym'),
            'price': float(m.group('price')),
        }
    m = _FILLED_RE.match(line)
    if m:
        ts = parse_ts(m.group('ts'))
        return {
            'kind': 'filled', 'ts': ts, 'symbol': m.group('sym'),
            'qty': float(m.group('qty')), 'price': float(m.group('price')),
            'order_link_id': m.group('link'),
        }
    m = _EXPIRED_RE.match(line)
    if m:
        ts = parse_ts(m.group('ts'))
        return {
            'kind': 'expired', 'ts': ts, 'symbol': m.group('sym'),
            'ttl': m.group('ttl'),
        }
    m = _CANCELLED_RE.match(line)
    if m:
        ts = parse_ts(m.group('ts'))
        return {
            'kind': 'cancelled_no_fill', 'ts': ts, 'symbol': m.group('sym'),
            'reason': m.group('reason'),
        }
    return None


def dedupe_key(event: dict) -> tuple:
    minute = event['ts'].strftime('%Y-%m-%d %H:%M')
    if event['kind'] in {'expired', 'cancelled_no_fill'}:
        return event['kind'], event['symbol'], minute
    if event['kind'] == 'filled':
        return event['kind'], event['symbol'], event.get('order_link_id') or minute
    if event['kind'] == 'placed':
        return event['kind'], event['symbol'], event['ts'].strftime('%Y-%m-%d %H:%M:%S')
    return event['kind'], event['symbol'], minute


def dedupe_events(events: Iterable[dict | None]) -> list[dict]:
    seen = set()
    out = []
    for event in events:
        if event is None:
            continue
        key = dedupe_key(event)
        if key in seen:
            continue
        seen.add(key)
        out.append(event)
    out.sort(key=lambda x: x['ts'])
    return out


def build_summary(events: list[dict], live_orders: list[dict]):
    totals = Counter()
    by_symbol = defaultdict(Counter)
    by_hour = defaultdict(Counter)
    for event in events:
        kind = event['kind']
        sym = event['symbol']
        hour = event['ts'].strftime('%Y-%m-%d %H')
        totals[kind] += 1
        by_symbol[sym][kind] += 1
        by_hour[hour][kind] += 1
    ae_live = []
    for order in live_orders:
        link = str(order.get('orderLinkId') or '')
        if not link.startswith('ae_'):
            continue
        ae_live.append(order)
        sym = str(order.get('symbol') or '')
        totals['still_live'] += 1
        by_symbol[sym]['still_live'] += 1
        created = order.get('createdTime')
        if created:
            hour = dt.datetime.fromtimestamp(int(created) / 1000, dt.timezone.utc).strftime('%Y-%m-%d %H')
            by_hour[hour]['still_live'] += 1
    return {
        'totals': dict(totals),
        'by_symbol': {k: dict(v) for k, v in sorted(by_symbol.items())},
        'by_hour': {k: dict(v) for k, v in sorted(by_hour.items())},
        'live_orders': ae_live,
    }


def read_events(log_path: Path, since: dt.datetime) -> list[dict]:
    events = []
    with log_path.open(encoding='utf-8', errors='ignore') as fh:
        for line in fh:
            m = _TS_RE.match(line)
            if not m:
                continue
            ts = parse_ts(m.group('ts'))
            if ts < since:
                continue
            evt = parse_event_line(line.rstrip('\n'))
            if evt is not None:
                events.append(evt)
    return dedupe_events(events)


def fetch_live_orders() -> list[dict]:
    from bybit_ws.api import bybit  # lazy import for CLI only
    r = bybit('GET', '/v5/order/realtime?category=linear&settleCoin=USDT&limit=50')
    if not isinstance(r, dict) or r.get('retCode') != 0:
        return []
    return ((r.get('result') or {}).get('list') or [])


def print_summary(summary: dict, hours: int) -> None:
    print(f'window_hours={hours}')
    order = ['placed', 'filled', 'expired', 'cancelled_no_fill', 'still_live']
    totals = summary['totals']
    print('totals ' + ' '.join(f'{k}={totals.get(k,0)}' for k in order))
    print('by_symbol')
    for sym, counts in sorted(summary['by_symbol'].items(), key=lambda kv: (-sum(kv[1].values()), kv[0])):
        print(' ', sym, ' '.join(f'{k}={counts.get(k,0)}' for k in order if counts.get(k,0)))
    print('by_hour')
    for hour, counts in summary['by_hour'].items():
        print(' ', hour, ' '.join(f'{k}={counts.get(k,0)}' for k in order if counts.get(k,0)))
    if summary['live_orders']:
        print('live_orders')
        for o in summary['live_orders']:
            print(' ', o.get('symbol'), 'qty', o.get('qty'), 'px', o.get('price'), 'link', o.get('orderLinkId'))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--hours', type=int, default=24)
    ap.add_argument('--log', type=Path, default=EVENTS_LOG)
    ap.add_argument('--no-exchange', action='store_true', help='skip live /v5/order/realtime fetch')
    args = ap.parse_args(argv)

    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=args.hours)
    events = read_events(args.log, since)
    live_orders = [] if args.no_exchange else fetch_live_orders()
    print_summary(build_summary(events, live_orders), args.hours)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
