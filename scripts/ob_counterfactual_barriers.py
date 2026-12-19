#!/usr/bin/env python3
"""Контрфакт OB-фильтра: исходы отсечённых входов с барьерами, не «дрейф до сегодня».

Прошлый замер (eval из скилла) считал «цена контрфакта → текущая цена без стопа»:
для записей от 12.11 это пятинедельный дрейф, к порогу отношения не имеет.
Здесь сделка моделируется как в проде: вход по цене контрфакта, дальше свечи 60m
до первого касания SL или TP либо до истечения горизонта.

Ключевой вопрос: предсказывает ли orderbook imbalance исход входа. Если у
отсечённых (imb < порога) исходы не хуже пропущенных — порог не фильтрует, а
просто режет поток.

Запуск:
  env -u PYTHONPATH /usr/bin/python3 ob_counterfactual_barriers.py [--days 21] [--sl 5] [--tp 5]
Ничего не пишет в БД, ключи не нужны (публичный market API).
"""
import argparse
import collections
import datetime as dt
import json
import os
import re
import sqlite3
import statistics
import time
import urllib.request

DB = os.path.expanduser('~/.local/share/bybit-ws/state.db')
KLINE = ('https://api.bybit.com/v5/market/kline?category=linear&symbol={}'
         '&interval=60&limit=1000')


def args():
    p = argparse.ArgumentParser()
    p.add_argument('--days', type=int, default=21, help='окно контрфактов, дней')
    p.add_argument('--sl', type=float, default=5.0, help='стоп, %% от входа')
    p.add_argument('--tp', type=float, default=5.0, help='тейк, %% от входа')
    p.add_argument('--horizon', type=float, default=72.0, help='горизонт, часов')
    p.add_argument('--side', default='Buy')
    p.add_argument('--dedupe-day', action='store_true',
                   help='считать один вход на (символ, сутки): записи идут пачками '
                        'по 5-минутному циклу и не независимы')
    return p.parse_args()


def load(side, days):
    con = sqlite3.connect(f'file:{DB}?mode=ro', uri=True, timeout=10)
    try:
        cut = int(time.time() - days * 86400)
        rows = con.execute(
            'SELECT symbol, entry_price, score, bb_pos, confidence, issues, ts '
            'FROM counterfactual_entries WHERE side=? AND ts>=? ORDER BY ts',
            (side, cut)).fetchall()
    finally:
        con.close()
    return rows


def bars(symbol):
    try:
        with urllib.request.urlopen(KLINE.format(symbol), timeout=20) as r:
            lst = json.load(r)['result']['list']
        return [(int(b[0]), float(b[2]), float(b[3]), float(b[4])) for b in reversed(lst)]
    except Exception as e:
        print(f'  ! {symbol}: {e}')
        return []


def imbalance(issues):
    m = re.search(r'imbalance: ([\d.]+)', issues or '')
    return float(m.group(1)) if m else None


def simulate(entry, side, series, ts_ms, sl_pct, tp_pct, horizon_h):
    """Вернуть (исход, ret_pct, часы_до_выхода). Исход: TP | SL | TIME | NODATA.

    entry — цена ФАКТИЧЕСКОГО входа. Для контрфакта это рыночная цена на баре
    сигнала, а НЕ entry_price из таблицы: там лежит цена лимитки ниже рынка
    (замер: медиана −1.24%, 18 из 20 записей), и вход по ней даёт мгновенный
    фиктивный плюс — WR раздувается до 97% и сравнение порогов теряет смысл.
    """
    end = ts_ms + int(horizon_h * 3600 * 1000)
    seg = [b for b in series if ts_ms <= b[0] <= end]
    if not seg:
        return 'NODATA', 0.0, 0.0
    sl = entry * (1 - sl_pct / 100) if side == 'Buy' else entry * (1 + sl_pct / 100)
    tp = entry * (1 + tp_pct / 100) if side == 'Buy' else entry * (1 - tp_pct / 100)
    for ts, _o, hi, lo in seg:
        if side == 'Buy':
            hit_sl, hit_tp = lo <= sl, hi >= tp
        else:
            hit_sl, hit_tp = hi >= sl, lo <= tp
        if hit_sl and hit_tp:          # оба в одном баре — берём консервативно стоп
            return 'SL', -sl_pct, (ts - ts_ms) / 3.6e6
        if hit_sl:
            return 'SL', -sl_pct, (ts - ts_ms) / 3.6e6
        if hit_tp:
            return 'TP', tp_pct, (ts - ts_ms) / 3.6e6
    last = seg[-1][3]
    ret = (last - entry) / entry * 100 * (1 if side == 'Buy' else -1)
    return 'TIME', ret, (seg[-1][0] - ts_ms) / 3.6e6


def summarize(label, results):
    if not results:
        print(f'{label:28} нет данных')
        return None
    rets = [r[1] for r in results]
    wins = sum(1 for r in rets if r > 0)
    kinds = collections.Counter(r[0] for r in results)
    mean = statistics.mean(rets)
    med = statistics.median(rets)
    print(f'{label:28} n={len(rets):4}  TP={kinds["TP"]:3} SL={kinds["SL"]:3} '
          f'TIME={kinds["TIME"]:3}  WR={wins/len(rets)*100:5.1f}%  '
          f'средний={mean:+6.2f}%  медиана={med:+6.2f}%')
    return {'n': len(rets), 'tp': kinds['TP'], 'sl': kinds['SL'],
            'wr': wins / len(rets) * 100, 'mean': mean, 'median': med}


def main():
    a = args()
    rows = load(a.side, a.days)
    if not rows:
        print('контрфактов нет')
        return 0
    print(f'контрфактов side={a.side}: {len(rows)} за {a.days} дн.  '
          f'барьер SL={a.sl}% TP={a.tp}% горизонт={a.horizon}ч')

    syms = sorted({r[0] for r in rows})
    print(f'символов: {len(syms)} — качаю свечи 60m…')
    cache = {s: bars(s) for s in syms}
    have = sum(1 for v in cache.values() if v)
    print(f'свечи получены: {have}/{len(syms)}')

    results, no_imb = [], []
    buckets = collections.defaultdict(list)
    seen = set()
    for symbol, entry_limit, score, bb_pos, conf, issues, ts in rows:
        series = cache.get(symbol) or []
        if not series or not entry_limit:
            continue
        if a.dedupe_day:
            key = (symbol, dt.datetime.fromtimestamp(ts, dt.timezone.utc).date())
            if key in seen:
                continue
            seen.add(key)
        # Вход по рынку на баре сигнала, не по цене лимитки (см. docstring simulate)
        bar = next((b for b in series if b[0] >= ts * 1000), None)
        if bar is None:
            continue
        entry = bar[1]
        outcome = simulate(entry, a.side, series, ts * 1000, a.sl, a.tp, a.horizon)
        if outcome[0] == 'NODATA':
            continue
        results.append(outcome)
        imb = imbalance(issues)
        if imb is None:
            no_imb.append(outcome)
        else:
            key = ('<0.45' if imb < 0.45 else '0.45-0.50' if imb < 0.50
                   else '0.50-0.55' if imb < 0.55 else '>=0.55')
            buckets[key].append(outcome)

    print('\n=== исходы с барьерами (это уже не дрейф) ===')
    summarize('все отсечённые', results)

    print('\n=== по полосам imbalance ===')
    order = ['<0.45', '0.45-0.50', '0.50-0.55', '>=0.55']
    for k in order:
        summarize(f'imb {k}', buckets.get(k, []))

    # прямой ответ на вопрос: предсказывает ли imbalance?
    low = buckets.get('<0.45', []) + buckets.get('0.45-0.50', [])
    high = buckets.get('0.50-0.55', []) + buckets.get('>=0.55', [])
    print('\n=== ниже 0.50 против 0.50 и выше ===')
    lo = summarize('imb < 0.50', low)
    hi = summarize('imb >= 0.50', high)
    if lo and hi:
        d_wr = hi['wr'] - lo['wr']
        d_mean = hi['mean'] - lo['mean']
        print(f'\nразница: WR {d_wr:+.1f} п.п., средний PnL {d_mean:+.2f} п.п.')
        # 30 независимых эпизодов на группу — минимум, ниже вердикт = шум.
        # Дедуп по (символ, сутки) обычно оставляет единицы: записи идут пачками
        # по 5-минутному циклу, и «333 контрфакта» легко оказываются 16 эпизодами.
        if lo['n'] < 30 or hi['n'] < 30:
            print('ВЕРДИКТ: данных недостаточно — '
                  f'независимых эпизодов {lo["n"]}/{hi["n"]} (нужно ≥30 на группу). '
                  'Порог НЕ трогать; копить дальше.')
        elif abs(d_mean) < 0.5:
            print('ВЕРДИКТ: imbalance НЕ разделяет исходы — порог режет поток без эджа')
        elif d_mean > 0:
            print('ВЕРДИКТ: высокий imbalance лучше — порог оправдан')
        else:
            print('ВЕРДИКТ: высокий imbalance ХУЖЕ — фильтр вредит')
    print('\nОговорка: SL/TP взяты плоскими (прод ставит BB-стоп и ATR-тейки), '
          'поэтому абсолютные цифры — приближение; сравнение групп корректно.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())