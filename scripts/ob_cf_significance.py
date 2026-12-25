#!/usr/bin/env python3
"""Значимость разницы групп OB-контрфакта: permutation-тест по mean PnL и WR.

Читает counterfactual_entries (mode=ro), считает барьерный исход по 60m-свечам
(как ob_counterfactual_barriers.py), дедуп по (символ, сутки), затем гоняет
перестановочный тест «порог 0.50» и бутстреп-CI среднего по полосам.

Запуск: env -u PYTHONPATH /usr/bin/python3 scripts/ob_cf_significance.py [--days 90]
"""
import argparse
import collections
import datetime as dt
import json
import os
import random
import re
import sqlite3
import statistics
import time
import urllib.request

DB = os.path.expanduser('~/.local/share/bybit-ws/state.db')
KLINE = ('https://api.bybit.com/v5/market/kline?category=linear&symbol={}'
         '&interval=60&limit=1000')


def bars(symbol):
    try:
        with urllib.request.urlopen(KLINE.format(symbol), timeout=20) as r:
            lst = json.load(r)['result']['list']
        return [(int(b[0]), float(b[2]), float(b[3]), float(b[4])) for b in reversed(lst)]
    except Exception as e:
        print(f'  ! {symbol}: {e}')
        return []


def simulate(entry, series, ts_ms, sl_pct, tp_pct, horizon_h):
    end = ts_ms + int(horizon_h * 3600 * 1000)
    seg = [b for b in series if ts_ms <= b[0] <= end]
    if not seg:
        return None
    sl, tp = entry * (1 - sl_pct / 100), entry * (1 + tp_pct / 100)
    for ts, _o, hi, lo in seg:
        hs, ht = lo <= sl, hi >= tp
        if hs:
            return -sl_pct
        if ht:
            return tp_pct
    return (seg[-1][3] - entry) / entry * 100


def perm_test(a, b, n=20000, seed=11):
    """Двусторонний permutation-тест на разницу средних."""
    rnd = random.Random(seed)
    obs = statistics.mean(b) - statistics.mean(a)
    pool = list(a) + list(b)
    k = len(a)
    cnt = 0
    for _ in range(n):
        rnd.shuffle(pool)
        if abs(statistics.mean(pool[k:]) - statistics.mean(pool[:k])) >= abs(obs):
            cnt += 1
    return obs, cnt / n


def boot_ci(xs, n=5000, seed=3):
    rnd = random.Random(seed)
    ms = sorted(statistics.mean(rnd.choices(xs, k=len(xs))) for _ in range(n))
    return ms[int(0.025 * n)], ms[int(0.975 * n)]


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--days', type=int, default=90)
    p.add_argument('--sl', type=float, default=5.0)
    p.add_argument('--tp', type=float, default=5.0)
    p.add_argument('--horizon', type=float, default=72.0)
    a = p.parse_args()

    con = sqlite3.connect(f'file:{DB}?mode=ro', uri=True, timeout=10)
    cut = int(time.time() - a.days * 86400)
    rows = con.execute("SELECT symbol, entry_price, issues, ts FROM counterfactual_entries "
                       "WHERE side='Buy' AND ts>=? ORDER BY ts", (cut,)).fetchall()
    con.close()
    syms = sorted({r[0] for r in rows})
    cache = {s: bars(s) for s in syms}
    seen, data = set(), []
    for sym, _ep, issues, ts in rows:
        key = (sym, dt.datetime.fromtimestamp(ts, dt.UTC).date())
        if key in seen:
            continue
        seen.add(key)
        series = cache.get(sym) or []
        bar = next((b for b in series if b[0] >= ts * 1000), None)
        if bar is None:
            continue
        m = re.search(r'imbalance: ([\d.]+)', issues or '')
        if not m:
            continue
        ret = simulate(bar[1], series, ts * 1000, a.sl, a.tp, a.horizon)
        if ret is None:
            continue
        data.append((float(m.group(1)), ret))

    print(f'эпизодов: {len(data)} за {a.days} дн. (дедуп символ×сутки)')
    if a.days > 40:
        print('ВНИМАНИЕ: 60m-свечи берутся limit=1000 (≈41 день) — окно фактически '
              'ограничено ~41 дн., более старые записи выпадают (n меняется между '
              'прогонами по мере сдвига окна).')

    for thr in (0.45, 0.50, 0.52, 0.55):
        lo = [r for i, r in data if i < thr]
        hi = [r for i, r in data if i >= thr]
        if len(lo) < 5 or len(hi) < 5:
            print(f'порог {thr}: n={len(lo)}/{len(hi)} — мало')
            continue
        obs, pv = perm_test(lo, hi)
        ci_lo, ci_hi = boot_ci(hi)
        wr_lo = sum(1 for x in lo if x > 0) / len(lo) * 100
        wr_hi = sum(1 for x in hi if x > 0) / len(hi) * 100
        print(f'порог {thr}: n<={len(lo)}/{len(hi)}  mean {statistics.mean(lo):+.2f}% vs '
              f'{statistics.mean(hi):+.2f}%  Δ={obs:+.2f} п.п. p={pv:.3f}  '
              f'WR {wr_lo:.1f} vs {wr_hi:.1f}%  CI(hi) [{ci_lo:+.2f}; {ci_hi:+.2f}]')

    # сколько эпизодов дал бы каждый порог и их суммарный «вклад»
    print('\nполосы:')
    buckets = collections.defaultdict(list)
    for i, r in data:
        key = '<0.45' if i < 0.45 else '0.45-0.50' if i < 0.50 else '0.50-0.55' if i < 0.55 else '>=0.55'
        buckets[key].append(r)
    for k in ('<0.45', '0.45-0.50', '0.50-0.55', '>=0.55'):
        xs = buckets.get(k, [])
        if not xs:
            continue
        lo, hi = boot_ci(xs)
        print(f'  {k:9} n={len(xs):3} mean {statistics.mean(xs):+.2f}% '
              f'CI [{lo:+.2f}; {hi:+.2f}] WR {sum(1 for x in xs if x > 0)/len(xs)*100:.0f}%')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
