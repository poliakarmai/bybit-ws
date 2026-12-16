"""Скринер «Что было дальше?» по шпаргалкам SoloTrade — прототип исследования.

Сетап 1 шпаргалки: закол минимума (liquidity sweep).
  low[i] < подтверждённый swing_low  И  close[i] > swing_low
Стоп — под минимумом свечи-закола (фитиль), цель — ближайший swing_high выше.

Меряем forward-статистику: кто первый, target или stop, в течение horizon баров.
Без ML, без оптимизации — базовая частота.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, '/home/openclaw/bybit-ws')
from bybit_ws.experiments.engine import fetch_klines  # noqa: E402

FEE = 0.00075          # вход maker 0.02% + выход taker 0.055% (как в paper_trade)
SLIP = 0.0002


def atr_series(kl, period=14):
    trs = []
    out = [0.0] * len(kl)
    for i, k in enumerate(kl):
        if i == 0:
            tr = k['high'] - k['low']
        else:
            pc = kl[i - 1]['close']
            tr = max(k['high'] - k['low'], abs(k['high'] - pc), abs(k['low'] - pc))
        trs.append(tr)
        out[i] = sum(trs[-period:]) / min(len(trs), period)
    return out


def swing_points(kl, k=3):
    """Фракталы: подтверждён на баре j+k. Возвращает списки (idx, price) для low и high."""
    lows, highs = [], []
    n = len(kl)
    for j in range(k, n - k):
        window_lo = [kl[m]['low'] for m in range(j - k, j + k + 1)]
        window_hi = [kl[m]['high'] for m in range(j - k, j + k + 1)]
        if kl[j]['low'] <= min(window_lo):
            lows.append((j, kl[j]['low']))
        if kl[j]['high'] >= max(window_hi):
            highs.append((j, kl[j]['high']))
    return lows, highs


def scan(symbol, interval='60', days=180, k=3, horizon=48, rr_min=0.0,
         atr_buf=0.25, require_reclaim=True, vol_mult=0.0, trend_filter=False):
    DAY = 86400000
    now = (int(time.time() * 1000) // DAY) * DAY   # окно фиксируем по суткам → кэш попадает
    kl = fetch_klines(symbol, interval, now - days * DAY, now)
    atr = atr_series(kl)

    ema50 = ema(kl, 50)
    ema100 = ema(kl, 100)
    ema200 = ema(kl, 200)

    lows, highs = swing_points(kl, k)
    # подтверждение: бар j доступен только с j+k
    conf_lo = sorted(lows, key=lambda x: x[0])
    conf_hi = sorted(highs, key=lambda x: x[0])

    events = []
    for i in range(max(k * 2, 200), len(kl) - 1):
        # последний подтверждённый swing low (j + k <= i)
        cands = [x for x in conf_lo if x[0] + k <= i and x[0] < i - 1]
        if not cands:
            continue
        j, sl_level = cands[-1]
        if not (kl[i]['low'] < sl_level):
            continue
        if require_reclaim and not (kl[i]['close'] > sl_level):
            continue
        entry = kl[i]['close']
        stop = kl[i]['low'] - atr_buf * atr[i]
        if stop >= entry:
            continue
        risk = entry - stop
        if risk <= 0:
            continue
        # ближайший swing high выше entry, подтверждённый до i
        tgt_c = [x for x in conf_hi if x[0] + k <= i and x[1] > entry]
        if not tgt_c:
            continue
        target = min((x[1] for x in tgt_c))
        reward = target - entry
        rr = reward / risk
        if rr < rr_min:
            continue
        if vol_mult > 0 and kl[i]['volume'] < vol_mult * (sum(x['volume'] for x in kl[i - 20:i]) / 20):
            continue
        if trend_filter and not (ema50[i] > ema100[i] > ema200[i]):
            continue

        # forward
        res, bars = None, 0
        mfe = mae = 0.0
        for m in range(i + 1, min(i + 1 + horizon, len(kl))):
            bars = m - i
            hi, lo = kl[m]['high'], kl[m]['low']
            mfe = max(mfe, (hi - entry) / entry)
            mae = min(mae, (lo - entry) / entry)
            if lo <= stop:                      # стоп проверяем первым (консервативно)
                res = 'SL'
                break
            if hi >= target:
                res = 'TP'
                break
        if res is None:
            res = 'TIME'
            px = kl[min(i + horizon, len(kl) - 1)]['close']
            r = (px - entry - (entry + px) * FEE) / risk
        elif res == 'TP':
            r = (target - entry - (entry + target) * FEE) / risk
        else:
            r = -1.0 - (entry + stop) * FEE / risk
        events.append(dict(sym=symbol, i=i, ts=kl[i]['open_time'], rr=round(rr, 2),
                           res=res, r=round(r, 3), bars=bars,
                           mfe=round(mfe, 4), mae=round(mae, 4)))
    return events, kl


def ema(kl, n):
    out = [0.0] * len(kl)
    a = 2 / (n + 1)
    out[0] = kl[0]['close']
    for i in range(1, len(kl)):
        out[i] = a * kl[i]['close'] + (1 - a) * out[i - 1]
    for i in range(min(n, len(out))):
        out[i] = sum(x['close'] for x in kl[:i + 1]) / (i + 1)
    return out


def agg(events):
    n = len(events)
    if not n:
        return dict(n=0)
    tp = sum(1 for e in events if e['res'] == 'TP')
    sl = sum(1 for e in events if e['res'] == 'SL')
    tm = sum(1 for e in events if e['res'] == 'TIME')
    rs = [e['r'] for e in events]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gp = sum(wins)
    gl = abs(sum(losses))
    return dict(n=n, tp=tp, sl=sl, time=tm,
                wr_tp=round(tp / n * 100, 1),
                pf=round(gp / gl, 2) if gl else None,
                avg_r=round(sum(rs) / n, 3),
                sum_r=round(sum(rs), 1),
                med_rr=round(sorted(e['rr'] for e in events)[n // 2], 2),
                avg_mae=round(sum(e['mae'] for e in events) / n * 100, 2))


if __name__ == '__main__':
    syms = sys.argv[1].split(',') if len(sys.argv) > 1 else ['BTCUSDT', 'ETHUSDT', 'SOLUSDT']
    iv = sys.argv[2] if len(sys.argv) > 2 else '60'
    days = int(sys.argv[3]) if len(sys.argv) > 3 else 180
    out = {}
    for s in syms:
        try:
            ev, kl = scan(s, iv, days)
            mid = len(kl) // 2
            is_ev = [e for e in ev if e['i'] < mid]
            oos_ev = [e for e in ev if e['i'] >= mid]
            out[s] = dict(all=agg(ev), is_=agg(is_ev), oos=agg(oos_ev), bars=len(kl))
            print(f"{s:10s} bars={len(kl):5d} n={len(ev):3d} PF={out[s]['all'].get('pf')} "
                  f"WR={out[s]['all'].get('wr_tp')}% avgR={out[s]['all'].get('avg_r')} | "
                  f"IS PF={out[s]['is_'].get('pf')} OOS PF={out[s]['oos'].get('pf')}")
        except Exception as e:
            print(f'{s}: ERROR {e}')
    Path('/tmp/sweep_scan_1.json').write_text(json.dumps(out, indent=1))