#!/usr/bin/env python3
"""Скрин: сколько даёт TTL лимитки на вход (2ч / 6ч / 12ч / 24ч).

Гипотеза (из разбора 9 снятых лимиток 20-21.12): TTL 2ч режет наливы, потому
что цена доходит до уровня позже. Здесь это измеряется на истории: 29 символов,
последние ~180 дней, часовые свечи для проверки налива, дневные — для BB/ATR
и для барьеров SL/TP.

Событие: на закрытии дневного бара i считаем lower/mid BB(20,2) и ATR(14),
уровень лимитки = max(lower*0.855, close*0.97) (прод-формула с потолком 3%).
Налив: low часового бара <= уровень внутри окна TTL от закрытия бара i.
Исход: SL = clamp(1.5*ATR, 3%, 10%) от входа, TP = mid на баре i;
барьеры по дневным high/low до 10 баров, оба в одном баре = SL;
консервативно: если в день налива low <= SL — считаем SL.

Замер без скора/фильтров OB/entry-judge и без комиссий — только ответ
«TTL 2ч против 12/24ч» на одной и той же выборке сигналов.
"""
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scripts.screen_bounce_confirm import (  # noqa: E402
    SYMBOLS, atr_series, bb_series, load_bars, outcome,
)

H1_CACHE = os.path.expanduser('~/.local/share/bybit-ws/experiments/screen_1h_cache.json')
DAYS = 180
TTLS = [2, 6, 12, 24]


def fetch_1h(sym, start_ms, end_ms):
    out = []
    cur = start_ms
    while cur < end_ms:
        q = urllib.parse.urlencode({
            'category': 'linear', 'symbol': sym, 'interval': '60',
            'start': cur, 'end': end_ms, 'limit': '1000',
        })
        ok = False
        for _ in range(3):
            try:
                with urllib.request.urlopen('https://api.bybit.com/v5/market/kline?' + q, timeout=20) as r:
                    d = json.loads(r.read())
                if d.get('retCode') == 0:
                    rows = d['result']['list']
                    ok = True
                    break
            except Exception:
                time.sleep(2)
        if not ok or not rows:
            break
        rows = sorted(rows, key=lambda x: int(x[0]))
        out += [[int(x[0]), float(x[2]), float(x[3])] for x in rows]  # ts, high, low
        nxt = int(rows[-1][0]) + 3600000
        if nxt <= cur:
            break
        cur = nxt
        time.sleep(0.15)
    return out


def load_1h(daily):
    if os.path.exists(H1_CACHE):
        return json.load(open(H1_CACHE))
    data = {}
    for s in daily:
        bars = daily[s]
        start = bars[-DAYS][0] if len(bars) > DAYS else bars[0][0]
        h = fetch_1h(s, start, bars[-1][0] + 86400000)
        if h:
            data[s] = h
    os.makedirs(os.path.dirname(H1_CACHE), exist_ok=True)
    json.dump(data, open(H1_CACHE, 'w'))
    return data


def run(daily, h1, ttl_h, cap=0.97, discount=0.855, horizon=10):
    rs = []
    for sym, bars in daily.items():
        hbars = h1.get(sym)
        if not hbars:
            continue
        bbs = bb_series(bars)
        atrs = atr_series(bars)
        start_i = max(20, len(bars) - DAYS)
        for i in range(start_i, len(bars) - 2):
            bb, atr = bbs[i], atrs[i]
            if not bb or not atr:
                continue
            lower, mid, _ = bb
            close = bars[i][4]
            if cap is None:
                level = lower * discount
            else:
                level = max(lower * discount, close * cap)
            if mid <= level:
                continue
            t0 = bars[i][0] + 86400000
            t1 = t0 + ttl_h * 3600 * 1000
            hit = None
            for hb in hbars:
                if hb[0] < t0:
                    continue
                if hb[0] >= t1:
                    break
                if hb[2] <= level:
                    hit = hb
                    break
            if not hit:
                continue
            sl_pct = min(0.10, max(0.03, 1.5 * atr / level))
            same_day_low = bars[i + 1][3] if bars[i + 1][0] < t1 else hit[2]
            rs.append(outcome(bars, i, level, sl_pct, mid, horizon, same_day_low))
    return rs


def stats(rs):
    if not rs:
        return {'n': 0}
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gp, gl = sum(wins), -sum(losses)
    return {
        'n': len(rs),
        'wr': round(len(wins) / len(rs) * 100, 1),
        'avgR': round(sum(rs) / len(rs), 3),
        'pf': round(gp / gl, 2) if gl else None,
    }


def main():
    daily = load_bars()
    h1 = load_1h(daily)
    print(f'symbols daily={len(daily)} h1={len(h1)} days={DAYS}')
    for ttl in TTLS:
        print(f'TTL {ttl:>2}ч ->', stats(run(daily, h1, ttl)))
    print('--- без потолка (discount 0.855, cap=None) ---')
    for ttl in TTLS:
        print(f'TTL {ttl:>2}ч ->', stats(run(daily, h1, ttl, cap=None)))


if __name__ == '__main__':
    main()
