#!/usr/bin/env python3
"""Расширенный скрин TTL входа: длинное окно + весь торгуемый универсум.

Отличие от `screen_ttl_fill.py`: окно и список символов задаются снаружи
(`--days`, `--symbols`/весь `scan_universe()`), кеши свечей отдельные (окно
другой длины нельзя мешать с 180-дневным кешем), и считается net-R после
комиссий (две стороны), чтобы цифра была сравнима с чужими бэктестами.

Метод (тот же, что в базовом скрине):
  сигнал на закрытии дневного бара i: BB(20,2), ATR(14);
  уровень лимитки = max(lower*0.855, close*cap) либо lower*0.855 при `--no-cap`;
  налив — low часового бара внутри окна TTL от открытия бара i+1;
  SL = clamp(1.5*ATR/level, 3%, 10%), TP = mid бара i; горизонт 10 баров;
  R в единицах риска, net-R = R − 2*fee/sl_pct (фандинг не учтён).

Запуск:
  cd ~/bybit-ws && set -a && . ~/.config/bybit-ws/env && set +a \\
    && env -u PYTHONPATH /usr/bin/python3 scripts/screen_ttl_fill_ext.py --days 365
"""
import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scripts.screen_bounce_confirm import (
    SYMBOLS,
    atr_series,
    bb_series,
    fetch_daily,
    outcome,
)

DATA = os.path.expanduser('~/.local/share/bybit-ws/experiments')
# tokenized stock/ETF — не крипта, в универсум входа не входят
NON_CRYPTO = {'SOXLUSDT', 'NVDAUSDT', 'QQQUSDT', 'XAUUSDT', 'XAGUSDT',
              'SKHYNIXUSDT', 'SNDKUSDT', 'SPYUSDT', 'TSLAUSDT'}


def get_symbols(mode):
    if mode == 'list':
        return list(SYMBOLS)
    syms = None
    try:
        from bybit_ws.universe import scan_universe  # noqa: WPS433
        syms = list(scan_universe())
    except Exception as exc:
        print(f'! scan_universe недоступен ({exc}), беру статический список', flush=True)
    if not syms:
        syms = list(SYMBOLS)
    return [s for s in dict.fromkeys(syms) if s not in NON_CRYPTO]


def cache_load(path):
    if not os.path.exists(path):
        return None
    with open(path) as fh:
        return json.load(fh)


def cache_save(path, data):
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    with open(path, 'w') as fh:
        json.dump(data, fh)


def load_daily(symbols, days, wait=0.15):
    path = os.path.join(DATA, f'screen_daily_ext_{days}.json')
    data = cache_load(path) or {}
    fresh = 0
    for s in symbols:
        if s in data and len(data[s]) >= min(days, 100):
            continue
        bars = fetch_daily(s)
        if len(bars) > 100:
            data[s] = bars
            fresh += 1
        time.sleep(wait)
    if fresh:
        cache_save(path, data)
    print(f'[daily] symbols={len(data)} свежих={fresh} days={days}', flush=True)
    return data


def fetch_1h_range(sym, start_ms, end_ms, limit=1000, sleep=0.15):
    """Часовые бары за диапазон с пагинацией НАЗАД по `end`.

    Питфолл Bybit: с параметром `start` эндпоинт отдаёт последние `limit` баров,
    т.е. диапазон игнорируется и в кеш попадает ~41 день вместо года (на этом
    уже один раз были получены «годовые» числа, посчитанные по 41 дню).
    Поэтому идём от `end` назад, следующий `end` = самый старый ts минус 1 мс.
    """
    out = []
    cur_end = end_ms
    while cur_end > start_ms:
        q = urllib.parse.urlencode({
            'category': 'linear', 'symbol': sym, 'interval': '60',
            'end': cur_end, 'limit': str(limit),
        })
        rows = []
        for _ in range(3):
            try:
                with urllib.request.urlopen('https://api.bybit.com/v5/market/kline?' + q, timeout=20) as r:
                    d = json.loads(r.read())
                if d.get('retCode') == 0:
                    rows = d['result']['list']
                    break
            except Exception:
                time.sleep(2)
        if not rows:
            break
        rows = sorted(rows, key=lambda x: int(x[0]))
        chunk = [[int(x[0]), float(x[2]), float(x[3])] for x in rows if int(x[0]) >= start_ms]
        out = chunk + out
        oldest = int(rows[0][0])
        nxt = oldest - 1
        if nxt >= cur_end:  # защита от зацикливания
            break
        cur_end = nxt
        if oldest <= start_ms:
            break
        time.sleep(sleep)
    seen, dedup = set(), []
    for b in out:
        if b[0] in seen:
            continue
        seen.add(b[0])
        dedup.append(b)
    dedup.sort()
    return dedup


def load_h1(daily, days):
    path = os.path.join(DATA, f'screen_1h_ext_{days}.json')
    data = cache_load(path) or {}
    fresh = 0
    for s, bars in daily.items():
        if s in data:
            continue
        start = bars[-days][0] if len(bars) > days else bars[0][0]
        h = fetch_1h_range(s, start, bars[-1][0] + 86400000)
        if h:
            data[s] = h
            fresh += 1
    if fresh:
        cache_save(path, data)
    print(f'[h1] symbols={len(data)} свежих={fresh}', flush=True)
    return data


def run(daily, h1, ttl_h, days, cap=0.97, discount=0.855, horizon=10):
    """Возвращает список (R, sl_pct) по событиям с наливом."""
    rs = []
    for sym, bars in daily.items():
        hbars = h1.get(sym)
        if not hbars:
            continue
        bbs = bb_series(bars)
        atrs = atr_series(bars)
        start_i = max(20, len(bars) - days)
        for i in range(start_i, len(bars) - 2):
            bb, atr = bbs[i], atrs[i]
            if not bb or not atr:
                continue
            lower, mid, _ = bb
            close = bars[i][4]
            level = lower * discount if cap is None else max(lower * discount, close * cap)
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
            rs.append((outcome(bars, i, level, sl_pct, mid, horizon, same_day_low), sl_pct))
    return rs


def stats(rows, fee):
    if not rows:
        return {'n': 0}
    net = [r - (2 * fee / sl_pct) for r, sl_pct in rows]
    wins = [r for r in net if r > 0]
    losses = [r for r in net if r <= 0]
    gp, gl = sum(wins), -sum(losses)
    return {
        'n': len(net),
        'wr': round(len(wins) / len(net) * 100, 1),
        'avgR': round(sum(net) / len(net), 3),
        'pf': round(gp / gl, 2) if gl else None,
        'avgR_gross': round(sum(r for r, _ in rows) / len(rows), 3),
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--days', type=int, default=365)
    p.add_argument('--eval-days', type=int, default=0,
                   help='считать только последние N дней (холдаут на том же кеше)')
    p.add_argument('--symbols', choices=['universe', 'list'], default='universe')
    p.add_argument('--ttls', default='2,6,12,24')
    p.add_argument('--discounts', default='', help='напр. 0.855,0.88,0.90,0.93 (только без cap)')
    p.add_argument('--fee', type=float, default=0.00055)
    p.add_argument('--no-cap', action='store_true', help='только сетка cap/без cap')
    a = p.parse_args()

    ttls = [int(x) for x in a.ttls.split(',')]
    eval_days = a.eval_days or a.days
    symbols = get_symbols(a.symbols)
    print(f'symbols={len(symbols)} days={a.days} eval_days={eval_days} fee={a.fee}', flush=True)
    daily = load_daily(symbols, a.days)
    h1 = load_h1(daily, a.days)

    out = {}
    if a.discounts:
        for disc in [float(x) for x in a.discounts.split(',')]:
            print(f'--- вход 0.855-сетка: discount={disc} ---', flush=True)
            for ttl in ttls:
                st = stats(run(daily, h1, ttl, eval_days, cap=None, discount=disc), a.fee)
                print(f'  d={disc} TTL {ttl:>2}ч -> {st}', flush=True)
                out[f'd{disc}_ttl{ttl}'] = st
    else:
        variants = [('cap0.97', 0.97), ('nocap', None)]
        if a.no_cap:
            variants = variants[1:]
        for name, cap in variants:
            print(f'--- вход {name} ---', flush=True)
            for ttl in ttls:
                st = stats(run(daily, h1, ttl, eval_days, cap=cap), a.fee)
                print(f'  TTL {ttl:>2}ч -> {st}', flush=True)
                out[f'{name}_ttl{ttl}'] = st

    os.makedirs(DATA, exist_ok=True)
    tag = 'disc' if a.discounts else 'base'
    res = os.path.join(DATA, f'screen_ttl_ext_{eval_days}d_{tag}.json')
    with open(res, 'w') as fh:
        json.dump({'symbols': symbols, 'days': a.days, 'eval_days': eval_days,
                   'fee': a.fee, 'results': out}, fh, ensure_ascii=False, indent=1)
    print(f'RESULT_FILE {res}', flush=True)


if __name__ == '__main__':
    main()
