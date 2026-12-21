#!/usr/bin/env python3
"""Скрин гипотезы «подтверждение отбоя» на дневных BB (не в прод).

Вопрос: даёт ли вход ПОСЛЕ подтверждения (касание lower band + закрытие выше
неё на том же баре) лучше исходы, чем лимитка на lower×discount?

Метод:
  - дневные свечи 30 символов AUTO_ENTRY_WATCH, ~600 дней;
  - BB(20,2) и ATR(14) по ЗАКРЫТЫМ барам (сигнал на закрытии бара t);
  - события:
      * touch_limit(d): low_t <= lower_t * d  → вход по лимитке на этом уровне;
      * bounce: low_t <= lower_t и close_t > lower_t → вход по open(t+1);
      * touch_only: low_t <= lower_t → вход по open(t+1) (контроль);
  - исходы: SL = clamp(1.5*ATR14, 3%, 10%) от входа, TP = middle band сигнала,
    барьеры по дневным high/low до горизонта 10 баров; оба в одном баре = SL;
  - метрики: n, WR, avgR, PF, медиана R. Нулевая гипотеза — случайный вход
    того же окна с той же геометрией (для ориентира, без p-value).

Вывод — только ориентир для решения «идти ли в experiments/», не PnL.
"""
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request

CACHE = os.path.expanduser('~/.local/share/bybit-ws/experiments/screen_daily_cache.json')
SYMBOLS = [
    'BTCUSDT', 'ETHUSDT', 'LTCUSDT', 'XRPUSDT', 'ADAUSDT', 'DOGEUSDT',
    'NEARUSDT', 'SUIUSDT', 'WLDUSDT', 'LINKUSDT', 'AAVEUSDT', 'AVAXUSDT',
    'INJUSDT', 'ONDOUSDT', 'ARBUSDT', 'ENAUSDT', 'FETUSDT', 'APTUSDT',
    'ATOMUSDT', 'SOLUSDT', 'HYPEUSDT', 'UNIUSDT', 'BNBUSDT', 'ALGOUSDT',
    'XMRUSDT', 'TAOUSDT', 'TRUMPUSDT', '1000PEPEUSDT', 'EGLDUSDT', 'XLMUSDT',
]


def fetch_daily(sym):
    q = urllib.parse.urlencode({'category': 'linear', 'symbol': sym, 'interval': 'D', 'limit': 1000})
    for _ in range(3):
        try:
            with urllib.request.urlopen('https://api.bybit.com/v5/market/kline?' + q, timeout=20) as r:
                d = json.loads(r.read())
            if d.get('retCode') == 0:
                rows = [[int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4])] for x in d['result']['list']]
                rows.sort()
                return rows
        except Exception:
            time.sleep(2)
    return []


def load_bars():
    if os.path.exists(CACHE):
        return json.load(open(CACHE))
    data = {}
    for s in SYMBOLS:
        bars = fetch_daily(s)
        if len(bars) > 100:
            data[s] = bars
        time.sleep(0.15)
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    json.dump(data, open(CACHE, 'w'))
    return data


def bb_series(bars, period=20, k=2.0):
    out = [None] * len(bars)
    for i in range(period - 1, len(bars)):
        closes = [b[4] for b in bars[i - period + 1:i + 1]]
        mid = sum(closes) / period
        var = sum((c - mid) ** 2 for c in closes) / period
        sd = math.sqrt(var)
        out[i] = (mid - k * sd, mid, mid + k * sd)
    return out


def atr_series(bars, period=14):
    out = [None] * len(bars)
    trs = []
    for i in range(1, len(bars)):
        h, l, pc = bars[i][2], bars[i][3], bars[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        if len(trs) >= period:
            out[i] = sum(trs[-period:]) / period
    return out


def outcome(bars, i, entry, sl_pct, tp, horizon=10, same_bar_low=None):
    """SL/TP по дневным барам от i+1; оба в одном баре = SL. Возврат R."""
    sl = entry * (1 - sl_pct)
    if same_bar_low is not None and same_bar_low <= sl:
        # консервативно: лимитка налилась и цена в том же баре ушла ниже SL
        return -1.0
    for j in range(i + 1, min(i + 1 + horizon, len(bars))):
        high, low = bars[j][2], bars[j][3]
        hit_sl = low <= sl
        hit_tp = high >= tp
        if hit_sl:
            return -1.0
        if hit_tp:
            return (tp - entry) / (entry - sl)
    last = bars[min(i + horizon, len(bars) - 1)][4]
    return (last - entry) / (entry - sl)


def metrics(rs):
    if not rs:
        return {'n': 0}
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gp = sum(wins)
    gl = -sum(losses)
    return {
        'n': len(rs),
        'wr': round(len(wins) / len(rs) * 100, 1),
        'avgR': round(sum(rs) / len(rs), 3),
        'pf': round(gp / gl, 2) if gl else None,
        'medR': round(sorted(rs)[len(rs) // 2], 2),
    }


def run(data, mode, discount=0.855, horizon=10):
    rs = []
    for sym, bars in data.items():
        bbs = bb_series(bars)
        atrs = atr_series(bars)
        for i in range(20, len(bars) - 2):
            bb = bbs[i]
            atr = atrs[i]
            if not bb or not atr:
                continue
            lower, mid, _upper = bb
            o, h, l, c, _ = bars[i][1], bars[i][2], bars[i][3], bars[i][4], bars[i][4]
            nxt_low = bars[i + 1][3]  # налив лимитки — только ПОСЛЕ сигнала (бар i+1), без лукапеда
            if mode == 'limit':
                level = lower * discount
                if nxt_low > level:
                    continue
                entry = level
            elif mode == 'limit_cap3':
                # прод-формула: max(lower×d, close×0.97) — потолок 3% от рынка
                level = max(lower * discount, c * 0.97)
                if nxt_low > level:
                    continue
                entry = level
            elif mode == 'bounce':
                if not (l <= lower and c > lower):
                    continue
                entry = bars[i + 1][1]
            elif mode == 'touch_open':
                if l > lower:
                    continue
                entry = bars[i + 1][1]
            else:
                raise ValueError(mode)
            sl_pct = min(0.10, max(0.03, 1.5 * atr / entry))
            if mid <= entry:
                continue
            same_bar_low = nxt_low if mode in ('limit', 'limit_cap3') else None
            rs.append(outcome(bars, i, entry, sl_pct, mid, horizon, same_bar_low))
    return metrics(rs)


def main():
    data = load_bars()
    print(f'symbols={len(data)} bars~{sum(len(v) for v in data.values())}')
    rows = []
    for mode, d in [('limit', 1.0), ('limit', 0.90), ('limit', 0.855),
                    ('limit_cap3', 0.855), ('touch_open', 0.0), ('bounce', 0.0)]:
        r = run(data, mode, d)
        label = f'{mode}{"" if not d else " d=" + str(d)}'
        rows.append((label, r))
        print(f'{label:18s} {r}')
    z = [r['avgR'] for _, r in rows if r.get('n')]
    print('spread avgR:', round(min(z), 3), '..', round(max(z), 3))


if __name__ == '__main__':
    main()
