#!/usr/bin/env python3
"""
GridSignal Scanner v5.1 — модуль скоринга для Telegram-бота.
v5.1: формулы 9-метрик перенесены в bybit_ws.signal_scoring (единый источник
для RPC /scan монитора); поведение v4.x сохранено (golden-тесты).
v4.0: SHORT-режим, честный Multi-TF (D/5/3), RSI(14) метрика.
Полный 9-метричный анализ топ-50 монет, возвращает топ-5 сигналов
для стратегии Bollinger Grid (LONG + SHORT).

Использует bybit CLI (ключи из ~/.config/bybit-cli/config).
Основной монитор (bybit-ws-async) использует api.py → env-ключи (EnvironmentFile).
"""

import json
import math
import subprocess

from bybit_ws import signal_scoring
from bybit_ws.api import bybit

# ═══════════════════════════════════════════════════════════════
# TIER MAP
# ═══════════════════════════════════════════════════════════════
# Тиры и списки — в signal_scoring (единый источник формул для RPC /scan, v5.1)
TIER_MAP = signal_scoring.TIER_MAP
TIER_SCORE = signal_scoring.TIER_SCORE
# Для SHORT: чем ниже тир — тем лучше для шорта (меньше ликвидности = легче падает)
TIER_SCORE_SHORT = signal_scoring.TIER_SCORE_SHORT
# Чёрный список — Tier E, мусор
BLACKLIST = signal_scoring.BLACKLIST


def run_bybit(*args: str) -> dict:
    """Выполнить bybit CLI и вернуть JSON."""
    try:
        result = subprocess.run(  # noqa: PLW1510 — returncode/stdout обрабатывается ниже
            ['bybit', *args],
            capture_output=True, text=True, timeout=25
        )
        if result.returncode != 0:
            return {'retCode': -1, 'retMsg': result.stderr.strip()}
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError:
            return {'retCode': 0, 'stdout': result.stdout}
    except subprocess.TimeoutExpired:
        return {'retCode': -1, 'retMsg': 'timeout'}
    except FileNotFoundError:
        return {'retCode': -1, 'retMsg': 'bybit not found'}


def get_top_tickers(limit: int = 50) -> list:
    """Получить топ-N монет по обороту."""
    result = bybit('GET', '/v5/market/tickers?category=linear')
    if result.get('retCode') != 0:
        return []
    tickers = result.get('result', {}).get('list', [])
    tickers.sort(key=lambda t: float(t.get('turnover24h', 0)), reverse=True)
    out = []
    for t in tickers[:limit]:
        if not t['symbol'].endswith('USDT'):
            continue
        if t['symbol'] in BLACKLIST:
            continue
        out.append(t)
    return out


def get_candles(symbol: str, interval: str = 'D', limit: int = 30) -> list | None:
    """Получить свечи (от старых к новым)."""
    result = bybit('GET',
                   f'/v5/market/kline?category=linear&symbol={symbol}&interval={interval}&limit={limit}')
    if result.get('retCode') != 0:
        return None
    try:
        candles = result.get('result', {}).get('list', [])
        if candles:
            return list(reversed(candles))
    except (KeyError, IndexError, TypeError):
        pass
    return None


def calc_bb(candles: list):
    """Рассчитать Bollinger Bands (20, 2)."""
    closes = [float(c[4]) for c in candles[-20:]]
    if len(closes) < 20:
        return None
    sma = sum(closes) / 20
    variance = sum((x - sma)**2 for x in closes) / 20
    std = math.sqrt(variance)
    return {
        'upper': sma + 2 * std,
        'middle': sma,
        'lower': sma - 2 * std,
        'current': closes[-1],
        'pos': ((closes[-1] - (sma - 2*std)) / (4*std)) * 100 if std > 0 else 50,
        'width': ((4*std) / sma) * 100 if sma > 0 else 10,
    }


def calc_rsi(candles: list, period: int = 14) -> float | None:
    """Рассчитать RSI(period) на закрытиях (Wilder smoothing)."""
    closes = [float(c[4]) for c in candles]
    if len(closes) < period + 1:
        return None
    
    # Initial avg gain/loss on first 'period' price changes (oldest data)
    gains = []
    losses = []
    for i in range(1, period + 1):
        delta = closes[i] - closes[i - 1]
        gains.append(max(delta, 0))
        losses.append(max(-delta, 0))
    
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    
    if avg_loss == 0:
        return 100.0
    
    # Wilder smoothing for remaining candles (chronological order)
    for i in range(period + 1, len(closes)):
        delta = closes[i] - closes[i - 1]
        gain = max(delta, 0)
        loss = max(-delta, 0)
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    
    if avg_loss == 0:
        return 100.0
    
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def count_down_days(candles: list) -> int:
    """Посчитать последовательные дни падения (close < open)."""
    count = 0
    for c in reversed(candles[-15:]):
        if float(c[4]) < float(c[1]):
            count += 1
        else:
            break
    return count


def count_up_days(candles: list) -> int:
    """Посчитать последовательные дни роста (close > open)."""
    count = 0
    for c in reversed(candles[-15:]):
        if float(c[4]) > float(c[1]):
            count += 1
        else:
            break
    return count


def score_coin(symbol: str, ticker: dict, interval: str = 'D') -> dict | None:
    """Полный 9-метричный LONG скоринг монеты. v4.0: +RSI, +честный TF."""
    if symbol in BANNED_SYMBOLS:
        return None
    # ── Фундамент ──
    tier = TIER_MAP.get(symbol, 'E')
    if tier == 'E':
        return None

    # ── BB на заданном TF ──
    candles = get_candles(symbol, interval, 30)
    if not candles or len(candles) < 20:
        return None
    bb = calc_bb(candles)
    if not bb:
        return None

    # Auto-skip до дорогих W/M-запросов (порядок проверок как до v5.1)
    if bb['pos'] > 80:
        return None
    turnover = float(ticker.get('turnover24h') or 0)
    if turnover < 1_000_000:
        return None

    down = count_down_days(candles)
    funding = float(ticker.get('fundingRate', 0))
    rsi_val = calc_rsi(candles)
    w_candles = get_candles(symbol, 'W', 30)
    m_candles = get_candles(symbol, 'M', 30)
    bb_w = calc_bb(w_candles) if w_candles else None
    bb_m = calc_bb(m_candles) if m_candles else None

    # ── Скоринг: формулы в signal_scoring (единый источник для RPC /scan).
    # wm_strict=True: W/M всегда добираются через REST — отсутствие TF = 1,
    # как до v5.1 (golden-тест зафиксирован поведение). ──
    result = signal_scoring.score_long({
        'symbol': symbol, 'tier': tier,
        'bb_pos': bb['pos'], 'bb_width': bb['width'],
        'streak_days': down, 'turnover': turnover, 'funding': funding,
        'w_pos': bb_w['pos'] if bb_w else None,
        'm_pos': bb_m['pos'] if bb_m else None,
        'rsi': rsi_val, 'wm_strict': True,
    })
    if not result:
        return None
    score = result['score']

    # ── ML Score (вес ×1, макс 5) — Phase 3 ──
    ml_score_val = None
    ml_adjusted = None
    try:
        from bybit_ws.ml_scorer import ml_adjusted_score
        # Строим сигнал-дикт для ML
        signal_dict = {
            'lower_bb': bb['lower'], 'upper_bb': bb['upper'],
            'middle_bb': bb['middle'], 'price': float(ticker.get('lastPrice', 0)),
            'entry': bb['lower'] * 0.97, 'score': score,
            'timeframe': interval, 'mode': 'long',
        }
        ml_adjusted = ml_adjusted_score(signal_dict)
        if ml_adjusted and ml_adjusted != score:
            ml_score_val = round(ml_adjusted, 1)
            # ML-бонус: мягкая коррекция
            ml_adjusted - score
            score = ml_adjusted  # заменяем на ML-скорректированный
    except ImportError:
        pass

    return {
        'symbol': symbol,
        'score': round(score, 1),
        'price': bb['current'],
        'lower_bb': bb['lower'],
        'upper_bb': bb['upper'],
        'middle_bb': bb['middle'],
        'bb_pos': round(bb['pos'], 1),
        'bb_width': round(bb['width'], 1),
        'down_days': down,
        'turnover': turnover,
        'funding': funding,
        'tier': tier,
        'rsi': round(rsi_val, 1) if rsi_val is not None else None,
        'ml_score': ml_score_val,
        'mode': 'LONG',
        'interval': interval,
    }


def score_short(symbol: str, ticker: dict, interval: str = 'D') -> dict | None:
    """9-метричный SHORT скоринг. Инвертированная логика: ищем перегретые монеты."""
    if symbol in BANNED_SYMBOLS:
        return None
    tier = TIER_MAP.get(symbol, 'E')
    if tier == 'E':
        return None
    
    # Для шорта: чем ниже тир — тем лучше (мусор легче шортить;
    # TIER_SCORE_SHORT — в signal_scoring)

    # ── BB на заданном TF ──
    candles = get_candles(symbol, interval, 30)
    if not candles or len(candles) < 20:
        return None
    bb = calc_bb(candles)
    if not bb:
        return None

    # Auto-skip до дорогих W/M-запросов: нет перегрева
    if bb['pos'] < 70:
        return None
    turnover = float(ticker.get('turnover24h') or 0)
    if turnover < 1_000_000:
        return None

    up = count_up_days(candles)
    funding = float(ticker.get('fundingRate', 0))
    rsi_val = calc_rsi(candles)
    w_candles = get_candles(symbol, 'W', 30)
    m_candles = get_candles(symbol, 'M', 30)
    bb_w = calc_bb(w_candles) if w_candles else None
    bb_m = calc_bb(m_candles) if m_candles else None

    # ── Скоринг: формулы в signal_scoring (единый источник для RPC /scan).
    # wm_strict=True: W/M всегда добираются через REST — отсутствие TF = 1,
    # как до v5.1 (golden-тест зафиксирован поведение). ──
    result = signal_scoring.score_short({
        'symbol': symbol, 'tier': tier,
        'bb_pos': bb['pos'], 'bb_width': bb['width'],
        'streak_days': up, 'turnover': turnover, 'funding': funding,
        'w_pos': bb_w['pos'] if bb_w else None,
        'm_pos': bb_m['pos'] if bb_m else None,
        'rsi': rsi_val, 'wm_strict': True,
    })
    if not result:
        return None
    score = result['score']

    return {
        'symbol': symbol,
        'score': round(score, 1),
        'price': bb['current'],
        'lower_bb': bb['lower'],
        'upper_bb': bb['upper'],
        'middle_bb': bb['middle'],
        'bb_pos': round(bb['pos'], 1),
        'bb_width': round(bb['width'], 1),
        'up_days': up,
        'turnover': turnover,
        'funding': funding,
        'tier': tier,
        'rsi': round(rsi_val, 1) if rsi_val is not None else None,
        'mode': 'SHORT',
        'interval': interval,
    }


# ═══════════════════════════════════════════════════════════════
# X10 SCORING FUNCTIONS (v4.1)
# ═══════════════════════════════════════════════════════════════

# Tier A/B только для x10 стратегий
X10_TIERS = {
    'BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'AVAXUSDT', 'LINKUSDT',
    'ADAUSDT', 'DOTUSDT', 'LTCUSDT', 'XRPUSDT', 'UNIUSDT',
    'NEARUSDT', 'ARBUSDT', 'OPUSDT', 'AAVEUSDT', 'INJUSDT',
    'ENAUSDT', 'ATOMUSDT', 'ALGOUSDT', 'FETUSDT', 'RUNEUSDT',
    'WLDUSDT', 'SUIUSDT',
}

ONE_WAY_X10 = {'XRPUSDT', 'ONDOUSDT', 'WLFIUSDT', 'ENJUSDT', 'ESPORTSUSDT',
               'AVAXUSDT', 'APTUSDT', 'SUIUSDT'}

# Символы в перманентном бане (убыточные, не торгуются НИКОГДА)
BANNED_SYMBOLS = signal_scoring.BANNED_SYMBOLS


def score_scalp(symbol: str, ticker: dict, interval: str = '5') -> dict | None:
    """BB Scalping M5 x10: касание полосы + RSI-фильтр."""
    if symbol in BANNED_SYMBOLS or symbol not in X10_TIERS:
        return None

    candles = get_candles(symbol, '5', 30)
    if not candles or len(candles) < 21:
        return None

    bb = calc_bb(candles)
    if not bb:
        return None

    closes = [float(c[4]) for c in candles]
    rsi_val = calc_rsi(candles)
    price = closes[-1]

    direction = None
    if price <= bb['lower'] * 1.005 and rsi_val is not None and rsi_val < 35:
        direction = 'LONG'
        entry = bb['lower']
        tp = bb['middle']
        sl = round(entry * 0.97, 8)
    elif price >= bb['upper'] * 0.995 and rsi_val is not None and rsi_val > 65:
        direction = 'SHORT'
        entry = price
        tp = bb['middle']
        sl = round(entry * 1.03, 8)
    else:
        return None

    # Score: RSI далеко от середины + близко к полосе = выше
    rsi_extreme = abs(rsi_val - 50) / 50 * 5  # 0..5
    bb_width = bb['upper'] - bb['lower']; bb_touch = (1 - min(abs(price - bb['lower']) / (bb_width if bb_width > 0 else 0.0001),
                        abs(price - bb['upper']) / (bb['upper'] - bb['lower']))) * 5
    score = round(rsi_extreme + bb_touch, 1)

    return {
        'symbol': symbol,
        'score': min(score, 10),
        'price': price,
        'lower_bb': bb['lower'],
        'upper_bb': bb['upper'],
        'middle_bb': bb['middle'],
        'bb_pos': round(bb['pos'], 1),
        'bb_width': round(bb['width'], 1),
        'turnover': float(ticker.get('turnover24h') or 0),
        'tier': TIER_MAP.get(symbol, 'C'),
        'rsi': round(rsi_val, 1) if rsi_val else None,
        'mode': f'SCALP_{direction}',
        'interval': '5',
        'direction': direction,
        'entry': round(entry, 8),
        'tp': round(tp, 8),
        'sl': sl,
    }


def score_mean_revert(symbol: str, ticker: dict, interval: str = 'D') -> dict | None:
    """Mean Reversion Extreme x10: BB% < 5% (LONG) или > 95% (SHORT)."""
    if symbol in BANNED_SYMBOLS or symbol not in X10_TIERS:
        return None

    candles = get_candles(symbol, 'D', 20)
    if not candles or len(candles) < 5:
        return None

    bb = calc_bb(candles)
    if not bb:
        return None

    bb_pos = bb['pos']
    direction = None
    entry = sl = tp = None

    if bb_pos < 5:
        direction = 'LONG'
        entry = bb['lower']
        tp = bb['middle']
        sl = round(entry * 0.95, 8)
    elif bb_pos > 95 and symbol not in ONE_WAY_X10:
        direction = 'SHORT'
        entry = bb['upper']
        tp = bb['middle']
        sl = round(entry * 1.05, 8)
    else:
        return None

    # Score: чем экстремальнее BB%, тем выше
    extreme = max(bb_pos, 100 - bb_pos)  # 95..100
    score = round(extreme / 10, 1)  # 9.5..10

    return {
        'symbol': symbol,
        'score': score,
        'price': bb['current'],
        'lower_bb': bb['lower'],
        'upper_bb': bb['upper'],
        'middle_bb': bb['middle'],
        'bb_pos': round(bb_pos, 1),
        'bb_width': round(bb['width'], 1),
        'turnover': float(ticker.get('turnover24h') or 0),
        'tier': TIER_MAP.get(symbol, 'C'),
        'mode': f'MEAN_{direction}',
        'interval': 'D',
        'direction': direction,
        'entry': round(entry, 8),
        'tp': round(tp, 8),
        'sl': sl,
    }


def score_funding_momentum(symbol: str, ticker: dict, interval: str = 'D') -> dict | None:
    """Funding Rate Momentum x10: экстремальный фондинг + BB-фильтр + тренд."""
    if symbol in BANNED_SYMBOLS or symbol not in X10_TIERS:
        return None

    candles = get_candles(symbol, 'D', 20)
    if not candles or len(candles) < 5:
        return None

    bb = calc_bb(candles)
    if not bb:
        return None

    funding = float(ticker.get('fundingRate', 0))
    closes = [float(c[4]) for c in candles]
    bb_pos = bb['pos']

    # 3-дневный тренд
    trend_3d = 0.0
    if len(closes) >= 4:
        trend_3d = (closes[-1] - closes[-4]) / closes[-4]

    direction = None
    entry = sl = tp = None

    # LONG: фондинг < -0.1% + BB% < 15%
    if funding < -0.001 and bb_pos < 15:
        direction = 'LONG'
        entry = bb['lower']
        tp = bb['middle']
        sl = round(entry * 0.96, 8)
    # SHORT: фондинг > +0.1% + BB% > 85% + тренд падает
    elif (funding > 0.001 and bb_pos > 85 and
          symbol not in ONE_WAY_X10 and trend_3d < 0):
        direction = 'SHORT'
        entry = bb['upper']
        tp = bb['middle']
        sl = round(entry * 1.04, 8)
    else:
        return None

    # Score: сила фондинга + BB-экстремальность
    funding_str = min(abs(funding) * 1000, 5)  # 0..5
    bb_str = max(bb_pos, 100 - bb_pos) / 20  # 0..5
    score = round(funding_str + bb_str, 1)

    return {
        'symbol': symbol,
        'score': min(score, 10),
        'price': bb['current'],
        'lower_bb': bb['lower'],
        'upper_bb': bb['upper'],
        'middle_bb': bb['middle'],
        'bb_pos': round(bb_pos, 1),
        'bb_width': round(bb['width'], 1),
        'turnover': float(ticker.get('turnover24h') or 0),
        'funding': funding,
        'tier': TIER_MAP.get(symbol, 'C'),
        'mode': f'FUNDING_{direction}',
        'interval': 'D',
        'direction': direction,
        'entry': round(entry, 8),
        'tp': round(tp, 8),
        'sl': sl,
    }


def scan(limit: int = 5, mode: str = 'long', interval: str = 'D',
         green_only: bool = False) -> list:
    """
    Основная функция: просканировать рынок, вернуть top-N сигналов.
    
    Args:
        limit: сколько сигналов вернуть
        mode: 'long', 'short', 'scalp', 'mean_revert', 'funding'
        interval: 'D', '5', '3', '15', '60', 'W', 'M'
        green_only: только BB < 25% (только для LONG)
    """
    tickers = get_top_tickers(50)
    if not tickers:
        return []

    if mode == 'scalp':
        score_func = score_scalp
    elif mode == 'mean_revert':
        score_func = score_mean_revert
    elif mode == 'funding':
        score_func = score_funding_momentum
    elif mode == 'short':
        score_func = score_short
    else:
        score_func = score_coin
    results = []
    
    for t in tickers:
        symbol = t['symbol']
        s = score_func(symbol, t, interval)
        if not s:
            continue
        
        if mode == 'long':
            if s['score'] < 3.5:
                continue
            if interval in ('5', '3', '15') and s.get('bb_width', 0) > 15:
                continue
            if green_only and s['bb_pos'] > 25:
                continue
        elif mode in ('scalp', 'mean_revert', 'funding'):
            # x10 стратегии: более жёсткий порог
            if s['score'] < 5.0:
                continue
        else:
            if s['score'] < 3.0:
                continue

        results.append(s)

    results.sort(key=lambda x: x['score'], reverse=True)
    return results[:limit]


if __name__ == '__main__':
    import argparse
    p = argparse.ArgumentParser(description='GridSignal Scanner v5.1')
    p.add_argument('--mode', default='long', choices=['long', 'short', 'scalp', 'mean_revert', 'funding'])
    p.add_argument('--tf', default='D', help='D/5/3/15/60/W/M')
    p.add_argument('--green', action='store_true', help='Green zone only')
    p.add_argument('--limit', type=int, default=5)
    p.add_argument('symbol', nargs='?', help='Specific symbol to scan')
    args = p.parse_args()
    
    if args.symbol:
        # Скан конкретного тикера
        tickers = get_top_tickers(100)
        ticker = next((t for t in tickers if t['symbol'] == args.symbol.upper()), None)
        if not ticker:
            # fallback: прямой запрос
            r = bybit('GET', f'/v5/market/tickers?category=linear&symbol={args.symbol.upper()}')
            if r.get('retCode') == 0:
                tlist = r.get('result', {}).get('list', [])
                if tlist:
                    ticker = tlist[0]
        if ticker:
            if args.mode == 'scalp':
                score_func = score_scalp
            elif args.mode == 'mean_revert':
                score_func = score_mean_revert
            elif args.mode == 'funding':
                score_func = score_funding_momentum
            elif args.mode == 'short':
                score_func = score_short
            else:
                score_func = score_coin
            s = score_func(args.symbol.upper(), ticker, args.tf)
            if s:
                print(json.dumps(s, indent=2, default=str))
            else:
                print(json.dumps({'error': 'No score', 'symbol': args.symbol.upper()}))
        else:
            print(json.dumps({'error': 'Symbol not found', 'symbol': args.symbol.upper()}))
    else:
        print(json.dumps(scan(args.limit, args.mode, args.tf, args.green), indent=2, default=str))
