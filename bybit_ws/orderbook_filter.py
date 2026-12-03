"""
Orderbook Imbalance Filter — отсев ложных входов по стакану (27.06.2026).

Считает bid_volume / (bid_volume + ask_volume) на ±0.5% от mid price.
LONG только если imbalance > 0.55, SHORT только если < 0.45.
Отсекает 40-60% ложных входов на пробоях BB.
"""
import time

IMBALANCE_LONG_THRESHOLD = 0.55
IMBALANCE_SHORT_THRESHOLD = 0.45
# LONG в даунтренде — это вход в перепроданность, а стакан там sell-heavy по
# определению (живой замер 12.11: 12 из 12 кандидатов 0.29-0.55, медиана 0.49).
# Порог 0.55 в этом режиме режет 100% сигналов, т.е. работает не фильтром, а
# запретом на лонги. Порог — калибровочный винт (config `orderbook.*`, deep-merge,
# дефолты ниже); цифры по отсечённым сигналам копятся в counterfactual_entries.
IMBALANCE_LONG_THRESHOLD_DOWNTREND = 0.45
IMBALANCE_DEPTH_PCT = 0.005  # ±0.5% от mid
ORDERBOOK_DEPTH = 50  # уровней стакана


def _orderbook_thresholds() -> tuple[float, float, float]:
    """Пороги (long, short, long_downtrend) из конфига `orderbook.*`, иначе дефолты."""
    try:
        from .config import get_config
        ob = get_config().get('orderbook') or {}
    except Exception:
        ob = {}
    return (
        float(ob.get('imbalance_long_threshold', IMBALANCE_LONG_THRESHOLD)),
        float(ob.get('imbalance_short_threshold', IMBALANCE_SHORT_THRESHOLD)),
        float(ob.get('imbalance_long_threshold_downtrend', IMBALANCE_LONG_THRESHOLD_DOWNTREND)),
    )

# Кеш на 5 секунд (экономия API-запросов в одном цикле)
_cache: dict = {}
_CACHE_TTL = 5


def get_orderbook_imbalance(symbol: str) -> float | None:
    """Получить bid/(bid+ask) imbalance для символа.

    Returns:
        float 0-1 (0.5 = нейтрально, >0.5 = покупатели давят) или None при ошибке.
    """
    now = time.time()
    if symbol in _cache and now - _cache[symbol]['ts'] < _CACHE_TTL:
        return _cache[symbol]['value']

    try:
        from .api import bybit
        data = bybit('GET',
            f'/v5/market/orderbook?category=linear&symbol={symbol}&limit={ORDERBOOK_DEPTH}')
        if not data or data.get('retCode') != 0:
            return None

        bids = data['result'].get('b', [])
        asks = data['result'].get('a', [])

        if not bids or not asks:
            return None

        best_bid = float(bids[0][0])
        best_ask = float(asks[0][0])
        mid = (best_bid + best_ask) / 2

        depth_low = mid * (1 - IMBALANCE_DEPTH_PCT)
        depth_high = mid * (1 + IMBALANCE_DEPTH_PCT)

        bid_vol = sum(float(b[1]) for b in bids if float(b[0]) >= depth_low)
        ask_vol = sum(float(a[1]) for a in asks if float(a[0]) <= depth_high)

        total = bid_vol + ask_vol
        if total == 0:
            return None

        imbalance = bid_vol / total
        _cache[symbol] = {'ts': now, 'value': imbalance}
        return imbalance

    except Exception:
        return None


def should_enter_by_imbalance(symbol: str, side: str, regime: str = '') -> tuple[bool, str]:
    """Проверить, стоит ли входить по стакану.

    Args:
        symbol: тикер
        side: 'Buy' (LONG) или 'Sell' (SHORT)
        regime: режим рынка (TRENDING_DOWN и т.п.) — в даунтренде порог LONG мягче

    Returns:
        (can_enter: bool, reason: str)
    """
    imbalance = get_orderbook_imbalance(symbol)
    if imbalance is None:
        # API недоступен — пропускаем (не блокируем вход)
        return True, "imbalance: no data (pass)"

    long_thr, short_thr, long_thr_dt = _orderbook_thresholds()
    long_thr = long_thr_dt if regime.startswith('TRENDING_DOWN') else long_thr

    if side == 'Buy' and imbalance < long_thr:
        return False, (
            f"imbalance: {imbalance:.2f} < {long_thr} "
            f"(sell pressure — skip LONG{', ' + regime if regime else ''})"
        )
    elif side == 'Sell' and imbalance > short_thr:
        return False, (
            f"imbalance: {imbalance:.2f} > {short_thr} "
            f"(buy pressure — skip SHORT)"
        )

    return True, f"imbalance: {imbalance:.2f} (OK)"
