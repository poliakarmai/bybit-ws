"""Проверка: чем entry_price в counterfactual_entries отличается от рынка в момент сигнала.

Если это цена лимитки ниже рынка (дисконт BB×entry_discount), то моделирование
входа по ней в момент сигнала даёт мгновенный «+дисконт» и завышает WR — тогда
любой барьерный контрфакт обязан входить по ЦЕНЕ РЫНКА на баре сигнала.
"""
import json
import os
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
    return [(int(b[0]), float(b[1]), float(b[4])) for b in reversed(lst)]


def main():
    cut = int(time.time() - 21 * 86400)
    con = sqlite3.connect(f'file:{DB}?mode=ro', uri=True, timeout=10)
    rows = con.execute(
        "SELECT symbol, entry_price, bb_pos, ts FROM counterfactual_entries "
        "WHERE side='Buy' AND ts>=? ORDER BY ts DESC LIMIT 20", (cut,)).fetchall()
    con.close()

    cache = {}
    diffs = []
    print(f"{'symbol':12} {'entry':>10} {'open@ts':>10} {'diff%':>7} {'bb_pos':>6}")
    for sym, entry, bb, ts in rows:
        if sym not in cache:
            cache[sym] = bars(sym)
        bar = next((b for b in cache[sym] if b[0] >= ts * 1000), None)
        if not bar:
            continue
        openp = bar[1]
        d = (entry - openp) / openp * 100
        diffs.append(d)
        print(f'{sym:12} {entry:10.5f} {openp:10.5f} {d:7.2f} {bb:6.1f}')

    if diffs:
        print(f'\nмедиана diff = {statistics.median(diffs):.2f}%   '
              f'средняя = {statistics.mean(diffs):.2f}%   n={len(diffs)}')
        neg = sum(1 for d in diffs if d < 0)
        print(f'дешевле рынка: {neg}/{len(diffs)}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())