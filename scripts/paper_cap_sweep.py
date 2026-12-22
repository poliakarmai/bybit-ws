#!/usr/bin/env python3
"""Paper-скрин: дистанция входа (cap) × TTL на сигналах эпохи 20.12.2026.

Вопрос (22.12.2026): 12 PostOnly-лимиток за сутки, 0 исполнений — цена
входа = min(3%, 1 ATR) ниже рынка, TTL 2ч. Насколько близко пускать лимит
и сколько держать, чтобы наливало?

Источник сигналов — `paper_variants.json` (seeds, собранные из trade_history
эпохи 20.12 до чистки фантомов): symbol, ts, base_level (фактическая цена
ордера), lower/mid/atr на день сигнала.

Рынок на момент сигнала берётся из лога `events.log`
(`📍 ENTRY CAP SYM: уровень $A → $B (ближе к рынку $M, …)` — окно ±15 мин),
фолбэк — base_level / 0.97 (потолок 3%).

Варианты: level = market × (1 − cap), cap ∈ {1%, 1.5%, 2%, 3%} × TTL {2ч, 6ч, 24ч}
+ базовая линия прод-уровня (base_level) с TTL 2ч и 24ч.
Резолв — как в paper_variants: налив по low часового бара в окне TTL,
SL = clamp(1.5×ATR, 3%, 10%), TP = middle BB дня сигнала, горизонт 10 дней,
оба в одном баре → SL.

Запуск: python3 scripts/paper_cap_sweep.py
"""
import datetime as dt
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request

DATA_DIR = os.path.expanduser('~/.local/share/bybit-ws')
STATE = os.path.join(DATA_DIR, 'paper_variants.json')
LOG = os.path.join(DATA_DIR, 'events.log')
HORIZON_H = 240

CAPS = (0.01, 0.015, 0.02, 0.03)
TTLS = (2, 6, 24)
BARS_CACHE = {}


def api(path, params):
    q = urllib.parse.urlencode(params)
    for _ in range(3):
        try:
            with urllib.request.urlopen('https://api.bybit.com' + path + '?' + q, timeout=20) as r:
                d = json.loads(r.read())
            if d.get('retCode') == 0:
                return d['result']
        except Exception:
            time.sleep(2)
    return {}


def h1_bars(symbol, start_ms):
    key = (symbol, start_ms // 3600000)
    if key in BARS_CACHE:
        return BARS_CACHE[key]
    out = []
    cur = start_ms
    while cur < int(time.time() * 1000):
        res = api('/v5/market/kline', {
            'category': 'linear', 'symbol': symbol, 'interval': '60',
            'start': cur, 'limit': '1000',
        })
        lst = res.get('list', [])
        if not lst:
            break
        rows = sorted((int(x[0]), float(x[2]), float(x[3]), float(x[4])) for x in lst)
        out += rows
        nxt = rows[-1][0] + 3600000
        if nxt <= cur:
            break
        cur = nxt
        time.sleep(0.2)
    BARS_CACHE[key] = out
    return out


def market_index():
    """(ts, symbol) → рынок из строк ENTRY CAP в events.log."""
    pat = re.compile(r'\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] 📍 ENTRY CAP (\w+): '
                     r'уровень \$[\d.]+ → \$[\d.]+ \(ближе к рынку \$([\d.]+),')
    out = []
    with open(LOG, encoding='utf-8', errors='replace') as f:
        for line in f:
            m = pat.search(line)
            if not m:
                continue
            ts = int(dt.datetime.strptime(m.group(1), '%Y-%m-%d %H:%M:%S')
                     .replace(tzinfo=dt.UTC).timestamp())
            out.append((ts, m.group(2), float(m.group(3))))
    return out


def market_at(caps, sym, ts, base_level):
    near = [c for c in caps if c[1] == sym and abs(c[0] - ts) <= 900]
    if near:
        return min(near, key=lambda c: abs(c[0] - ts))[2]
    return round(base_level / 0.97, 6)


def resolve(level, ttl_h, ts, atr, mid, bars):
    """→ (status, R): waiting | unfilled | filled | closed."""
    t0 = ts * 1000
    t1 = t0 + ttl_h * 3600 * 1000
    if not bars or bars[-1][0] < t0:
        return 'waiting', None
    fill_idx = next((i for i, b in enumerate(bars) if t0 <= b[0] < t1 and b[2] <= level), None)
    if fill_idx is None:
        return ('unfilled', None) if time.time() * 1000 > t1 else ('waiting', None)
    entry = level
    sl_pct = min(0.10, max(0.03, 1.5 * atr / entry))
    sl = entry * (1 - sl_pct)
    r_unit = entry - sl
    for b in bars[fill_idx + 1:]:
        if b[0] > t0 + HORIZON_H * 3600 * 1000:
            break
        if b[2] <= sl:
            return 'closed', -1.0
        if b[1] >= mid:
            return 'closed', (mid - entry) / r_unit
    if time.time() * 1000 > t0 + HORIZON_H * 3600 * 1000:
        return 'closed', (bars[-1][3] - entry) / r_unit
    return 'filled', None


def main():
    st = json.load(open(STATE))
    items = st.get('items') or []
    caps = market_index()
    print(f'seeds={len(items)} cap_lines={len(caps)}')
    names = [f'cap{c:g}_{t}h' for c in CAPS for t in TTLS] + ['prod_2h', 'prod_24h']
    res = {n: [] for n in names}
    for it in items:
        sym, ts, base = it['symbol'], it['ts'], it['base_level']
        mkt = market_at(caps, sym, ts, base)
        bars = h1_bars(sym, ts * 1000 - 3600000)
        for cap in CAPS:
            level = round(mkt * (1 - cap), 6)
            for ttl in TTLS:
                res[f'cap{cap:g}_{ttl}h'].append(
                    resolve(level, ttl, ts, it['atr'], it['mid'], bars))
        res['prod_2h'].append(resolve(base, 2, ts, it['atr'], it['mid'], bars))
        res['prod_24h'].append(resolve(base, 24, ts, it['atr'], it['mid'], bars))
        print(f"  #{it['id']} {sym} ts={ts} base={base} mkt={mkt} gap={100 * (1 - base / mkt):.2f}%")
    print('\nвариант            filled closed   WR    avgR')
    for n in names:
        vs = res[n]
        filled = [v for v in vs if v[0] in ('filled', 'closed')]
        closed = [v for v in vs if v[0] == 'closed']
        rs = [v[1] for v in closed if v[1] is not None]
        wr = round(100 * sum(1 for r in rs if r > 0) / len(rs), 1) if rs else None
        avg = round(sum(rs) / len(rs), 3) if rs else None
        print(f'{n:18s} {len(filled):6d} {len(closed):6d} {str(wr):>6s} {str(avg):>7s}')


if __name__ == '__main__':
    main()
