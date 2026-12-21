#!/usr/bin/env python3
"""Проверка трейлинга/TP на ЧАСОВЫХ барах (глубокий лимит 0.855×lower, TTL 24ч).

Дневной скрин показал у трейлинга WR 86% / PF 20 — это подозрительно похоже
на оптимизм дневных барьеров (цена выхода берётся по trail, хотя бар мог
провалиться ниже). Здесь то же событие (налив по 1h-барам в окне 24ч от
закрытия дневного бара) и выходы считаются по часовым барам, с conservative
правилом: если бар пробил и trail, и SL — берётся худший для позиции уровень.

Варианты: mid (текущий TP), 2R, trail 1.0/1.5 ATR, только SL.
Горизонт 5 дней (120 часовых баров). ATR — дневной, со дня сигнала.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scripts.screen_bounce_confirm import atr_series, bb_series, load_bars  # noqa: E402
from scripts.screen_ttl_fill import DAYS, load_1h  # noqa: E402

HORIZON_H = 120
TTL_H = 24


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
        'medR': round(sorted(rs)[len(rs) // 2], 2),
    }


def outcome_1h(hbars, start_idx, entry, sl, tp, trail_mult, atr, horizon=HORIZON_H):
    high_water = entry
    sl_cur = sl
    r_unit = entry - sl
    for k in range(start_idx + 1, min(len(hbars), start_idx + 1 + horizon)):
        _ts, high, low = hbars[k]
        if trail_mult:
            hw = max(high_water, high)
            tr = hw - trail_mult * atr
            new_sl = max(sl_cur, tr)
            # консервативно: если тот же бар пробил новый стоп — выходим по нему
            if low <= new_sl:
                return (new_sl - entry) / r_unit
            sl_cur, high_water = new_sl, hw
            continue
        # без трейлинга: SL/TP, оба в одном баре = SL
        if low <= sl_cur:
            return -1.0
        if tp is not None and high >= tp:
            return (tp - entry) / r_unit
    last = hbars[min(start_idx + horizon, len(hbars) - 1)][2]
    return (last - entry) / r_unit


def run(daily, h1, mode):
    rs = []
    for sym, bars in daily.items():
        hbars = h1.get(sym)
        if not hbars:
            continue
        bbs, atrs = bb_series(bars), atr_series(bars)
        for i in range(max(20, len(bars) - DAYS), len(bars) - 2):
            bb, atr = bbs[i], atrs[i]
            if not bb or not atr:
                continue
            lower, mid, upper = bb
            level = lower * 0.855
            if mid <= level:
                continue
            t0 = bars[i][0] + 86400000
            t1 = t0 + TTL_H * 3600 * 1000
            fill = next((k for k, hb in enumerate(hbars) if t0 <= hb[0] < t1 and hb[2] <= level), None)
            if fill is None:
                continue
            sl = level * (1 - min(0.10, max(0.03, 1.5 * atr / level)))
            if mode == 'mid':
                rs.append(outcome_1h(hbars, fill, level, sl, mid, None, atr))
            elif mode == '2R':
                rs.append(outcome_1h(hbars, fill, level, sl, level + 2 * (level - sl), None, atr))
            elif mode == 'trail1.0':
                rs.append(outcome_1h(hbars, fill, level, sl, None, 1.0, atr))
            elif mode == 'trail1.5':
                rs.append(outcome_1h(hbars, fill, level, sl, None, 1.5, atr))
            elif mode == 'sl_only':
                rs.append(outcome_1h(hbars, fill, level, sl, None, None, atr))
    return stats(rs)


def main():
    daily = load_bars()
    h1 = load_1h(daily)
    print(f'symbols daily={len(daily)} h1={len(h1)} window={DAYS}d')
    for mode in ('sl_only', 'mid', '2R', 'trail1.0', 'trail1.5'):
        print(f'{mode:9s} ->', run(daily, h1, mode))


if __name__ == '__main__':
    main()
