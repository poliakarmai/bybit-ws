"""Изолируем эдж сигнала «закол» от выбора цели: фиксированные ATR-стоп/цель.

Сравниваем 4 класса событий на 1ч/4ч:
  sweep+reclaim   — low < swing_low, close > swing_low   (шпаргалка: сигнал)
  sweep+close_bel — low < swing_low, close < swing_low   (шпаргалка: пропустить)
  touch_only      — low < swing_low без ухода (контроль)
Плюс зеркальные шорт-версии на swing_high.
"""
from __future__ import annotations

import json
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, '/home/openclaw/bybit-ws')
sys.path.insert(0, '/home/openclaw/.hermes/profiles/poliakarm/cache/scratch')
from bybit_ws.experiments.engine import fetch_klines  # noqa: E402
from sweep_scan import atr_series, swing_points, ema  # noqa: E402

FEE = 0.00075


def collect(symbol, interval='60', days=180, k=3, buf=0.1):
    DAY = 86400000
    now = (int(time.time() * 1000) // DAY) * DAY   # окно фиксируем по суткам → кэш попадает
    kl = fetch_klines(symbol, interval, now - days * DAY, now)
    atr = atr_series(kl)
    lows, highs = swing_points(kl, k)
    ema50, ema100, ema200 = ema(kl, 50), ema(kl, 100), ema(kl, 200)
    out = []
    for i in range(max(k * 2, 220), len(kl)):
        c = kl[i]
        for kind, pts, side in (('low', lows, 'long'), ('high', highs, 'short')):
            cands = [x for x in pts if x[0] + k <= i and x[0] < i - 1]
            if not cands:
                continue
            lvl = cands[-1][1]
            if side == 'long':
                if not (c['low'] < lvl):
                    continue
                reclaim = c['close'] > lvl
                entry = c['close']
                stop = c['low'] - buf * atr[i]
                risk = entry - stop
            else:
                if not (c['high'] > lvl):
                    continue
                reclaim = c['close'] < lvl
                entry = c['close']
                stop = c['high'] + buf * atr[i]
                risk = stop - entry
            if risk <= 0 or atr[i] <= 0:
                continue
            out.append(dict(sym=symbol, i=i, side=side, reclaim=reclaim, entry=entry,
                            stop=stop, risk=risk, atr=atr[i],
                            uptrend=ema50[i] > ema100[i] > ema200[i],
                            dntrend=ema50[i] < ema100[i] < ema200[i],
                            vol_ratio=c['volume'] / (sum(x['volume'] for x in kl[i - 20:i]) / 20) if i >= 20 else 1.0))
    return out, kl


def forward_fixed(ev, kl, sl_atr, tp_atr, horizon):
    """Возврат результата в R (риск = sl_atr × ATR), комиссия round-trip вычтена."""
    risk_px = sl_atr * ev['atr']
    fee_r = (2 * FEE * ev['entry']) / risk_px      # round-trip в R-единицах
    for m in range(ev['i'] + 1, min(ev['i'] + 1 + horizon, len(kl))):
        hi, lo = kl[m]['high'], kl[m]['low']
        if ev['side'] == 'long':
            if lo <= ev['entry'] - risk_px:        # стоп первым (консервативно)
                return -1.0 - fee_r
            if hi >= ev['entry'] + tp_atr * ev['atr']:
                return tp_atr / sl_atr - fee_r
        else:
            if hi >= ev['entry'] + risk_px:
                return -1.0 - fee_r
            if lo <= ev['entry'] - tp_atr * ev['atr']:
                return tp_atr / sl_atr - fee_r
    px = kl[min(ev['i'] + horizon, len(kl) - 1)]['close']
    raw = (px - ev['entry']) / risk_px if ev['side'] == 'long' else (ev['entry'] - px) / risk_px
    return raw - fee_r


def stats(rows):
    n = len(rows)
    if not n:
        return dict(n=0)
    rs = [x for x in rows]
    wins = [x for x in rs if x > 0]
    losses = [x for x in rs if x <= 0]
    gl = abs(sum(losses))
    return dict(n=n, wr=round(len(wins) / n * 100, 1),
                pf=round(sum(wins) / gl, 2) if gl else None,
                avg_r=round(sum(rs) / n, 3),
                sum_r=round(sum(rs), 1))


if __name__ == '__main__':
    syms = (sys.argv[1].split(',') if len(sys.argv) > 1 else
            ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'LTCUSDT', 'XRPUSDT'])
    iv = sys.argv[2] if len(sys.argv) > 2 else '60'
    days = int(sys.argv[3]) if len(sys.argv) > 3 else 180
    allres = {}
    for s in syms:
        ev, kl = collect(s, iv, days)
        for sl_atr in (0.5, 1.0, 1.5):
            for tp_atr in (1.0, 2.0, 3.0):
                bucket = defaultdict(list)
                for e in ev:
                    r = forward_fixed(e, kl, sl_atr, tp_atr, 48)
                    tag = f"{e['side']}|{'reclaim' if e['reclaim'] else 'noreclaim'}"
                    bucket[tag].append(r)
                    bucket[f"{tag}|trend_ok" if (
                        (e['side'] == 'long' and e['uptrend']) or
                        (e['side'] == 'short' and e['dntrend'])) else f"{tag}|trend_no"].append(r)
                for tag, v in bucket.items():
                    key = (s, tag, sl_atr, tp_atr)
                    allres[str(key)] = stats(v)
        # печать компактно по базовым классам при 1.0/2.0
        print(f'=== {s} iv={iv} days={days}')
        for sl_atr, tp_atr in ((1.0, 2.0),):
            bucket = defaultdict(list)
            for e in ev:
                r = forward_fixed(e, kl, sl_atr, tp_atr, 48)
                bucket[f"{e['side']}|{'reclaim' if e['reclaim'] else 'noreclaim'}"].append(r)
            for tag, v in sorted(bucket.items()):
                print(f"  sl{sl_atr}tp{tp_atr} {tag:22s}", stats(v))
    Path('/tmp/sweep_signal_edge.json').write_text(json.dumps(allres, indent=1))