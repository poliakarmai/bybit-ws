#!/usr/bin/env python3
"""Скрин геометрии выхода (TP/SL) на дневных BB-входах.

Вход: тот же, что в screen_bounce_confirm — лимитка на lower×d, налив по
минимуму следующего дневного бара (без лукапеда), SL = clamp(1.5×ATR14,
3%, 10%). Сравниваются варианты TP:

  mid      — middle BB на баре сигнала (текущий прод);
  upper    — upper BB на баре сигнала;
  kR       — TP на расстоянии k×риск (R) от входа (k = 0.5, 1, 1.5, 2, 3);
  partial  — 50% на mid, 50% на upper (частичный TP);
  trail    — трейлинг по максимуму: стоп двигается за max_high − 1.0×ATR;
  sl_only  — без TP, только SL (для ориентира);

Плюс варианты SL: 1.0×ATR, 1.5×ATR (текущий), 2.5×ATR.

Метрики: n, WR, avgR, PF. Горизонт 20 баров. Обязательные ограничения:
SL и TP в одном баре → SL; консервативный SL в день налива.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scripts.screen_bounce_confirm import atr_series, bb_series, load_bars  # noqa: E402

HORIZON = 20


def evaluate(bars, i, entry, sl_pct, tp_kind, tp_mid, tp_upper, atr, atr_mult=1.5):
    sl = entry * (1 - sl_pct)
    r_unit = entry - sl
    tp = None
    if tp_kind == 'mid':
        tp = tp_mid
    elif tp_kind == 'upper':
        tp = tp_upper
    elif tp_kind.endswith('R'):
        tp = entry + float(tp_kind[:-1]) * r_unit
    elif tp_kind == 'partial':
        tp = tp_mid
    elif tp_kind == 'sl_only':
        tp = None
    elif tp_kind == 'trail':
        tp = None

    high_water = entry
    for j in range(i + 1, min(i + 1 + HORIZON, len(bars))):
        high, low, close = bars[j][2], bars[j][3], bars[j][4]
        if tp_kind == 'trail':
            high_water = max(high_water, high)
            trail = high_water - atr_mult * atr
            if low <= max(trail, sl):
                px = max(trail, sl)
                return (px - entry) / r_unit, 'trail'
            continue
        hit_sl = low <= sl
        hit_tp = (tp is not None and high >= tp)
        if hit_sl:
            return -1.0, 'SL'
        if hit_tp:
            if tp_kind == 'partial':
                # половина на mid, остаток на upper; при недоборе — по close горизонта
                rest = None
                for k in range(j + 1, min(i + 1 + HORIZON, len(bars))):
                    if bars[k][3] <= sl:
                        rest = -1.0
                        break
                    if bars[k][2] >= tp_upper:
                        rest = (tp_upper - entry) / r_unit
                        break
                if rest is None:
                    rest = (bars[min(i + HORIZON, len(bars) - 1)][4] - entry) / r_unit
                return 0.5 * ((tp_mid - entry) / r_unit) + 0.5 * rest, 'partial'
            return (tp - entry) / r_unit, 'TP'
    return (bars[min(i + HORIZON, len(bars) - 1)][4] - entry) / r_unit, 'horizon'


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


def run(data, discount=1.0, tp_kind='mid', atr_mult=1.5, sl_mult=1.5):
    out = []
    for sym, bars in data.items():
        bbs = bb_series(bars)
        atrs = atr_series(bars)
        for i in range(20, len(bars) - 2):
            bb, atr = bbs[i], atrs[i]
            if not bb or not atr:
                continue
            lower, mid, upper = bb
            level = lower * discount
            nxt = bars[i + 1]
            if nxt[3] > level:
                continue
            entry = level
            sl_pct = min(0.10, max(0.03, atr_mult * atr / entry))
            r, _reason = evaluate(bars, i, entry, sl_pct, tp_kind, mid, upper, atr, sl_mult)
            out.append(r)
    return stats(out)


def main():
    data = load_bars()
    print(f'symbols={len(data)}')

    variants = [
        ('mid', 'mid', 1.5, 1.5),
        ('upper', 'upper', 1.5, 1.5),
        ('0.5R', '0.5R', 1.5, 1.5),
        ('1R', '1R', 1.5, 1.5),
        ('1.5R', '1.5R', 1.5, 1.5),
        ('2R', '2R', 1.5, 1.5),
        ('3R', '3R', 1.5, 1.5),
        ('partial', 'partial', 1.5, 1.5),
        ('trail1.0', 'trail', 1.0, 1.5),
        ('trail1.5', 'trail', 1.5, 1.5),
        ('sl_only', 'sl_only', 1.5, 1.5),
        ('mid sl1.0', 'mid', 1.0, 1.5),
        ('mid sl2.5', 'mid', 2.5, 1.5),
        ('2R sl1.0', '2R', 1.0, 1.5),
        ('2R sl2.5', '2R', 2.5, 1.5),
    ]
    for label, tp, am, sm in variants:
        print(f'{label:12s} d=1.00 ->', run(data, 1.0, tp, am, sm))
    print('--- глубокий лимит d=0.855 ---')
    for label, tp, am, sm in [('mid', 'mid', 1.5, 1.5), ('upper', 'upper', 1.5, 1.5),
                              ('2R', '2R', 1.5, 1.5), ('partial', 'partial', 1.5, 1.5),
                              ('trail', 'trail', 1.5, 1.0)]:
        print(f'{label:12s} d=0.855 ->', run(data, 0.855, tp, am, sm))


if __name__ == '__main__':
    main()
