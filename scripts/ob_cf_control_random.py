"""Негативный контроль к ob_counterfactual_barriers: случайные входы, тот же период.

Если у случайных входов WR такой же (~90%), то метод/барьеры не различают
ничего, и любые выводы из контрфакта — артефакт. Честный контроль обязан
показать близкий к «безубыточному» результат (SL≈TP → WR около 50% минус спред
волатильности), а не 90%.
"""
import json
import os
import random
import sqlite3
import statistics
import time
import urllib.request

DB = os.path.expanduser('~/.local/share/bybit-ws/state.db')


def bars(symbol):
    url = (f'https://api.bybit.com/v5/market/kline?category=linear&symbol={symbol}'
           '&interval=60&limit=1000')
    with urllib.request.urlopen(url, timeout=20) as r:
        lst = json.load(r)['result']['list']
    return [(int(b[0]), float(b[2]), float(b[3]), float(b[4])) for b in reversed(lst)]


def simulate(entry, series, ts_ms, sl_pct, tp_pct, horizon_h):
    end = ts_ms + int(horizon_h * 3600 * 1000)
    seg = [b for b in series if ts_ms <= b[0] <= end]
    if not seg:
        return None
    sl = entry * (1 - sl_pct / 100)
    tp = entry * (1 + tp_pct / 100)
    for ts, _o, hi, lo in seg:
        hs, ht = lo <= sl, hi >= tp
        if hs and ht:
            return 'SL', -sl_pct
        if hs:
            return 'SL', -sl_pct
        if ht:
            return 'TP', tp_pct
    last = seg[-1][3]
    return 'TIME', (last - entry) / entry * 100


def main():
    cut = int(time.time() - 21 * 86400)
    con = sqlite3.connect(f'file:{DB}?mode=ro', uri=True, timeout=10)
    rows = con.execute(
        "SELECT DISTINCT symbol FROM counterfactual_entries WHERE side='Buy' AND ts>=?",
        (cut,)).fetchall()
    con.close()
    syms = [r[0] for r in rows]
    random.seed(7)

    for sl, tp in ((5.0, 5.0), (3.0, 6.0), (5.0, 2.5)):
        results = []
        for sym in syms:
            series = bars(sym)
            if len(series) < 100:
                continue
            # случайные моменты внутри того же 21-дневного окна
            for _ in range(30):
                i = random.randrange(0, len(series) - 1)
                ts = series[i][0]
                if ts < (cut) * 1000:
                    continue
                entry = series[i][3]
                o = simulate(entry, series, ts, sl, tp, 72)
                if o:
                    results.append(o)
        if not results:
            print(f'SL={sl} TP={tp}: нет данных')
            continue
        rets = [r[1] for r in results]
        wr = sum(1 for x in rets if x > 0) / len(rets) * 100
        print(f'СЛУЧАЙНЫЕ ВХОДЫ SL={sl}% TP={tp}%: n={len(rets)} '
              f'WR={wr:5.1f}%  средний={statistics.mean(rets):+6.2f}%')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())