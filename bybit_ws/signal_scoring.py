"""signal_scoring: чистый 9-метричный скоринг Bollinger Grid (LONG/SHORT).

Извлечено из gridsignal_scanner.py (вербатим формул) — единый источник истины
для standalone-сканера и RPC /scan монитора. Модуль ЧИСТЫЙ: без сети, без
импортов из api/ws_client; единственная внешняя зависимость — ml_scorer
(ленивая, fail-open).

Контракт score_long/score_short:
    метрики → {'score': float, 'breakdown': dict} | None
    None = авто-пропуск монеты (tier E, BB вне зоны, оборот < $1M).

Деградация W/M (RPC-кеш монитора подписан на D и W, M недоступен):
    m_pos=None → wm_score считается только по W (односторонний = 3, никогда 5),
    D/W/M-бонусы не начисляются (требуют оба старших TF). Ожидаемо и протестировано.
"""

# ── Тиры (перенесено из gridsignal_scanner.py без изменений) ──
TIER_MAP = {
    'BTCUSDT': 'S', 'ETHUSDT': 'S',
    'SOLUSDT': 'A', 'LTCUSDT': 'A', 'XRPUSDT': 'A', 'ADAUSDT': 'A',
    'DOTUSDT': 'A', 'LINKUSDT': 'A', 'UNIUSDT': 'A', 'AVAXUSDT': 'A',
    'SUIUSDT': 'A', 'NEARUSDT': 'A', 'APTUSDT': 'A',
    'ARBUSDT': 'B', 'OPUSDT': 'B', 'AAVEUSDT': 'B', 'INJUSDT': 'B',
    'ONDOUSDT': 'B', 'ENAUSDT': 'B', 'FETUSDT': 'B', 'WLDUSDT': 'B',
    'ATOMUSDT': 'B', 'ALGOUSDT': 'B', 'RUNEUSDT': 'B',
    'ACHUSDT': 'C', 'ASTERUSDT': 'C', 'GRAMUSDT': 'C', 'HYPEUSDT': 'C',
    'ZECUSDT': 'C', 'BCHUSDT': 'C', 'EGLDUSDT': 'C', 'VETUSDT': 'C',
    'FILUSDT': 'C', 'SANDUSDT': 'C', 'MANAUSDT': 'C', 'GALAUSDT': 'C',
    'DOGEUSDT': 'D', 'SHIBUSDT': 'D', 'PEPEUSDT': 'D',
}
TIER_SCORE = {'S': 10, 'A': 8, 'B': 6, 'C': 4, 'D': 2, 'E': 0}

# Для SHORT: чем ниже тир — тем лучше для шорта (меньше ликвидности = легче падает)
TIER_SCORE_SHORT = {'S': 1, 'A': 3, 'B': 5, 'C': 7, 'D': 9, 'E': 0}

# Чёрный список — Tier E, мусор
BLACKLIST = {'TRUMPUSDT', 'MELANIAUSDT', 'BONKUSDT', 'FLOKIUSDT', 'WIFUSDT'}

# Символы в перманентном бане (убыточные, не торгуются НИКОГДА)
BANNED_SYMBOLS = {'BLESSUSDT'}


def bb_score(bb_pos: float, mode: str) -> int:
    """BB-скор (вес ×3). LONG: чем ниже % — тем лучше. SHORT: чем выше — тем лучше."""
    if mode == 'short':
        if bb_pos > 95:
            return 15
        if bb_pos > 85:
            return 12
        if bb_pos > 80:
            return 8
        if bb_pos > 75:
            return 5
        return 2
    # long
    if bb_pos < 10:
        return 15
    if bb_pos < 25:
        return 12
    if bb_pos < 40:
        return 8
    if bb_pos < 60:
        return 5
    if bb_pos < 75:
        return 3
    return 1


def volume_score(turnover: float) -> int | None:
    """Объём (вес ×2). None → авто-пропуск монеты (оборот < $1M)."""
    if turnover < 1_000_000:
        return None
    if turnover > 500_000_000:
        return 10
    if turnover > 100_000_000:
        return 8
    if turnover > 50_000_000:
        return 7
    if turnover > 20_000_000:
        return 6
    if turnover > 10_000_000:
        return 5
    if turnover > 5_000_000:
        return 4
    return 2


def streak_score(days: int, mode: str) -> int:
    """Серия дней падения (LONG) / роста (SHORT), макс 10."""
    if days >= 5:
        return 10
    if days >= 3:
        return 8
    if days >= 2:
        return 5
    if days >= 1:
        return 3
    return 1


def wm_score(bb_pos: float, w_pos: float | None, m_pos: float | None,
             mode: str, strict: bool = False) -> int:
    """Weekly+Monthly BB согласованность (вес ×1, макс 5).

    strict=True: отсутствие любого старшего TF → 1 (точное старое поведение
    сканера, где W и M всегда добираются через REST).
    Деградация (strict=False, RPC-кеш без M): односторонний скор по W = 3,
    никогда не 5 (5 требует оба старших TF).
    """
    if w_pos is None and m_pos is None:
        return 1
    if strict and (w_pos is None or m_pos is None):
        return 1
    if mode == 'short':
        w_hot = w_pos is not None and w_pos > 50
        m_hot = m_pos is not None and m_pos > 50
        if w_hot and m_hot:
            return 5
        if w_hot or m_hot:
            return 3
        return 1
    # long
    w_cold = w_pos is not None and w_pos < 50
    m_cold = m_pos is not None and m_pos < 50
    if w_cold and m_cold:
        return 5
    if w_cold or m_cold:
        return 3
    return 1


def funding_score(funding: float, mode: str) -> int:
    """Фандинг (вес ×1, макс 5). LONG: близок к нулю — хорошо. SHORT: положительный — хорошо."""
    if mode == 'short':
        if funding > 0.0003:
            return 5
        if funding > 0.0001:
            return 4
        if funding > 0.00005:
            return 3
        if funding > 0:
            return 2
        return 1
    # long
    abs_f = abs(funding)
    if abs_f < 0.00005:
        return 5
    if abs_f < 0.0001:
        return 4
    if abs_f < 0.0002:
        return 3 if funding > 0 else 2
    if abs_f < 0.0004:
        return 2
    return 0


def volatility_score(width: float, mode: str) -> int:
    """Ширина BB / волатильность (вес ×1, макс 5). LONG: средняя — хорошо. SHORT: широкая — хорошо."""
    if mode == 'short':
        if width > 15:
            return 5
        if width > 10:
            return 4
        if width > 6:
            return 3
        if width > 3:
            return 2
        return 1
    # long
    if 3 <= width <= 8:
        return 5
    if 1 <= width < 3 or 8 < width <= 15:
        return 3
    return 1


def quality_score(bb_pos: float, width: float, mode: str) -> int:
    """Качество отскока/разворота (вес ×1, макс 5)."""
    if mode == 'short':
        quality = ((100 - bb_pos) / 100) * width
    else:
        quality = (bb_pos / 100) * width
    if quality <= 0.5:
        return 5
    if quality <= 1.5:
        return 4
    if quality <= 3.0:
        return 3
    if quality <= 5.0:
        return 2
    return 1


def rsi_score(rsi: float | None, mode: str) -> int:
    """RSI (вес ×1, макс 5). None (нет данных) → 1 (нейтрально)."""
    if rsi is None:
        return 1
    if mode == 'short':
        if rsi > 75:
            return 5
        if rsi > 70:
            return 4
        if rsi > 60:
            return 3
        if rsi > 50:
            return 2
        return 1
    # long
    if rsi < 25:
        return 5
    if rsi < 30:
        return 4
    if rsi < 40:
        return 3
    if rsi < 50:
        return 2
    return 1


def _raw_score(bd: dict) -> float:
    """Взвешенная сумма метрик. Веса: 1+3+2+2+1+1+1+1+1 = 13, макс = 120."""
    return (bd['fundamental'] * 1 + bd['bb'] * 3 + bd['volume'] * 2 +
            bd['streak'] * 2 + bd['wm'] * 1 + bd['funding'] * 1 +
            bd['volatility'] * 1 + bd['quality'] * 1 + bd['rsi'] * 1)


def score_long(metrics: dict) -> dict | None:
    """9-метричный LONG скоринг. metrics: bb_pos, bb_width, streak_days,
    turnover, funding, w_pos, m_pos, rsi, tier. None = авто-пропуск."""
    tier = metrics.get('tier') or TIER_MAP.get(metrics.get('symbol', ''), 'E')
    if metrics.get('symbol') in BANNED_SYMBOLS:
        return None
    if tier == 'E':
        return None
    fundamental = TIER_SCORE[tier]

    bb_pos = metrics.get('bb_pos')
    if bb_pos is None or bb_pos > 80:          # авто-пропуск: перегрев
        return None
    vol = volume_score(metrics.get('turnover', 0))
    if vol is None:                             # авто-пропуск: мусор по обороту
        return None

    bd = {
        'fundamental': fundamental,
        'bb': bb_score(bb_pos, 'long'),
        'volume': vol,
        'streak': streak_score(metrics.get('streak_days', 0), 'long'),
        'wm': wm_score(bb_pos, metrics.get('w_pos'), metrics.get('m_pos'), 'long',
                       strict=metrics.get('wm_strict', False)),
        'funding': funding_score(metrics.get('funding', 0), 'long'),
        'volatility': volatility_score(metrics.get('bb_width', 0), 'long'),
        'quality': quality_score(bb_pos, metrics.get('bb_width', 0), 'long'),
        'rsi': rsi_score(metrics.get('rsi'), 'long'),
    }
    score = round(_raw_score(bd) / 12.0, 1)

    # ── Бонус BB-согласованности D/W/M (требует оба старших TF) ──
    w_pos, m_pos = metrics.get('w_pos'), metrics.get('m_pos')
    if w_pos is not None and m_pos is not None:
        if bb_pos < 25 and w_pos < 50 and m_pos < 50:
            score += 0.4
        elif bb_pos < 50 and w_pos < 50 and m_pos < 50:
            score += 0.3
        elif bb_pos < 50 and w_pos > 75:
            score -= 0.1

    # ── RSI-бонус: перепродано + низкий BB = конфлюенс ──
    rsi = metrics.get('rsi')
    if rsi is not None and rsi < 30 and bb_pos < 25:
        score += 0.3

    return {'score': round(score, 1), 'breakdown': bd}


def score_short(metrics: dict) -> dict | None:
    """9-метричный SHORT скоринг. Инвертированная логика: ищем перегретые монеты."""
    tier = metrics.get('tier') or TIER_MAP.get(metrics.get('symbol', ''), 'E')
    if metrics.get('symbol') in BANNED_SYMBOLS:
        return None
    if tier == 'E':
        return None
    fundamental = TIER_SCORE_SHORT.get(tier, 0)

    bb_pos = metrics.get('bb_pos')
    if bb_pos is None or bb_pos < 70:          # авто-пропуск: нет перегрева
        return None
    vol = volume_score(metrics.get('turnover', 0))
    if vol is None:
        return None

    bd = {
        'fundamental': fundamental,
        'bb': bb_score(bb_pos, 'short'),
        'volume': vol,
        'streak': streak_score(metrics.get('streak_days', 0), 'short'),
        'wm': wm_score(bb_pos, metrics.get('w_pos'), metrics.get('m_pos'), 'short',
                       strict=metrics.get('wm_strict', False)),
        'funding': funding_score(metrics.get('funding', 0), 'short'),
        'volatility': volatility_score(metrics.get('bb_width', 0), 'short'),
        'quality': quality_score(bb_pos, metrics.get('bb_width', 0), 'short'),
        'rsi': rsi_score(metrics.get('rsi'), 'short'),
    }
    score = round(_raw_score(bd) / 12.0, 1)

    # ── Бонус: все TF перегреты (требует оба старших TF) ──
    w_pos, m_pos = metrics.get('w_pos'), metrics.get('m_pos')
    if w_pos is not None and m_pos is not None:
        if bb_pos > 85 and w_pos > 50 and m_pos > 50:
            score += 0.4
        elif bb_pos > 75 and w_pos > 50 and m_pos > 50:
            score += 0.3

    # ── RSI-бонус: перекуплено + высокий BB = конфлюенс ──
    rsi = metrics.get('rsi')
    if rsi is not None and rsi > 70 and bb_pos > 85:
        score += 0.3

    return {'score': round(score, 1), 'breakdown': bd}


def apply_ml_adjustment(score: float, signal_dict: dict) -> float:
    """ML-коррекция скоринга (fail-open: ML недоступен → исходный score)."""
    try:
        from .ml_scorer import ml_adjusted_score
        ml_adjusted = ml_adjusted_score({**signal_dict, 'score': score})
        if ml_adjusted is not None and ml_adjusted != score:
            return ml_adjusted
    except ImportError:
        pass
    except Exception:                            # noqa: BLE001 — ML fail-open по контракту
        pass
    return score