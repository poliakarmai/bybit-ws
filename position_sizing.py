"""
Position Sizing — динамический расчёт маржи от % депозита.

Принцип: депозит = страховка на кросс-марже.
Входим малой долей, остальное страхует от ликвидации.

Параметры читаются из конфига (position_sizing:) с фоллбеком на хардкод.
"""

import json
import math
import os
import time
from pathlib import Path

from .alerts import log_event
from .api import bybit, fetch_atr
from .config import get_config

# === Фоллбек-константы (если конфиг не задан) ===
# ponytail: значения обязаны совпадать с _DEFAULT_POSITION_SIZING в config.py — расхождение ловит tests/test_position_sizing_config.py
_FB_LONG_RISK = 0.20       # 20% депозита в риске (LONG/SHORT 3x)
_FB_X10_RISK = 0.05        # 5% депозита в риске (x10 стратегии)
_FB_DCA_RISK = 0.10        # 10% для DCA
_FB_PUMP_RISK = 0.06       # 6% для памп-шортов
_FB_MAX_POSITIONS = 5      # макс одновременных позиций
_FB_MIN_MARGIN = 5.0       # пол: Bybit $5 минимум
_FB_MAX_SHARE = 0.40       # потолок: не более 40% бюджета на одну позицию
_FB_MIN_DEPOSIT = 30.0     # мин депозит для торговли

DEPOSIT_CACHE = {"value": None, "ts": 0}
DEPOSIT_CACHE_TTL = 120    # кеш на 2 минуты

# Троттлинг лога «депозит < min»: calculate_margin зовётся на КАЖДОГО кандидата
# (десятки за цикл), без подавления один гейт давал сотни строк в час
# (инцидент 31.10.2026: 305 строк за 1.5 суток; 539 за 6ч 16.12). Логируем
# первое срабатывание, далее не чаще раза в час — сигнал сохраняется, спам нет.
_DEPOSIT_LAST_LOG_TS: float = 0.0
DEPOSIT_LOG_COOLDOWN = 3600

CORRELATION_FILE = os.path.expanduser('~/.local/share/bybit-ws/correlation.json')
CORRELATION_STALENESS = 900  # 15 минут
CORRELATION_LIMIT_PCT = 40   # дефолт 40%


def check_correlation_shadow(symbol: str, margin: float) -> bool:
    """Проверить корреляционный лимит в shadow-режиме.
    
    Читает correlation.json (пишется живым циклом), находит flagged пары,
    строит кластеры коррелированных символов, суммирует маржу через RPC.
    Если маржа кластера > лимита (дефолт 40%) — логирует "заблокировал бы",
    но НЕ блокирует.
    
    Args:
        symbol: символ для проверки (BTCUSDT, ETHUSDT, ...)
        margin: маржа новой позиции в USDT
        
    Returns:
        True всегда (shadow-режим не блокирует)
    """
    # Fail-open: файл не существует или не читается
    if not os.path.exists(CORRELATION_FILE):
        return True
    
    try:
        mtime = os.path.getmtime(CORRELATION_FILE)
        age = time.time() - mtime
        if age > CORRELATION_STALENESS:
            log_event(f'⚠️ корреляция: данные протухли ({age:.0f}с > {CORRELATION_STALENESS}с), shadow пропущен')
            return True
        
        with open(CORRELATION_FILE) as f:
            corr_data = json.load(f)
        
        # Формат: {"flagged": [["BTCUSDT", "ETHUSDT", 0.85], ...], "timestamp": "..."}
        flagged = corr_data.get('flagged', [])
        if not flagged:
            return True
        
        # Построить кластеры из flagged пар
        clusters: dict[str, set[str]] = {}
        for sym1, sym2, corr in flagged:
            # Найти существующий кластер для sym1 или sym2
            cluster_key = None
            for key, members in clusters.items():
                if sym1 in members or sym2 in members:
                    cluster_key = key
                    break
            
            if cluster_key is None:
                # Новый кластер
                cluster_key = sym1
                clusters[cluster_key] = {sym1, sym2}
            else:
                # Добавить в существующий
                clusters[cluster_key].add(sym1)
                clusters[cluster_key].add(sym2)
        
        # Найти кластер символа
        symbol_cluster = None
        cluster_symbols: set[str] = set()
        for key, members in clusters.items():
            if symbol in members:
                symbol_cluster = key
                cluster_symbols = members
                break
        
        if symbol_cluster is None:
            # Символ не в кластере — пропускаем
            return True
        
        # Получить маржу всех позиций через RPC
        try:
            from .api import fetch_positions
        except ImportError:      # импорт корневым модулем (тесты/скрипты)
            from api import fetch_positions
        positions = fetch_positions()
        if not positions:
            return True
        
        # Суммировать маржу кластера
        cluster_margin = margin  # новая позиция
        total_margin = margin
        for pos in positions:
            sym = pos.get('symbol')
            pos_margin = float(pos.get('margin', 0) or 0)
            total_margin += pos_margin
            if sym in cluster_symbols:
                cluster_margin += pos_margin
        
        if total_margin <= 0:
            return True
        
        # Получить лимит из конфига
        limit_pct = _p('correlation_limit_pct', CORRELATION_LIMIT_PCT)
        threshold = total_margin * (limit_pct / 100)
        
        # Проверить превышение
        if cluster_margin > threshold:
            cluster_pct = (cluster_margin / total_margin) * 100
            log_event(
                f'🔍 КОРРЕЛЯЦИЯ (shadow): {symbol} превысил бы кластер {symbol_cluster} '
                f'{cluster_pct:.1f}% > {limit_pct}% — вход РАЗРЕШЁН (shadow)'
            )
        
        return True
        
    except Exception as e:
        # Fail-open на любой ошибке
        log_event(f'⚠️ корреляция: ошибка чтения {CORRELATION_FILE}: {e}, shadow пропущен')
        return True


def _ps_cfg():
    """Загрузить секцию position_sizing из конфига (ленивый синглтон)."""
    try:
        return get_config().get('position_sizing', {}) or {}
    except Exception:
        return {}


def _p(key: str, default):
    """Прочитать параметр из конфига с фоллбеком."""
    return _ps_cfg().get(key, default)


def _sl_cfg(key: str, default):
    """Параметр ATR-стопа из секции `sl` — тот же источник, что у `unified_sl`.

    Один ключ на сайзинг и на стоп: иначе сайзинг считает риск по 2.0×ATR,
    а стоп ставится на 1.5×ATR, и «постоянный риск» врёт на треть.
    """
    try:
        return (get_config().get('sl', {}) or {}).get(key, default)
    except Exception:
        return default


def get_deposit() -> float:
    """Депозит = стоимость счёта целиком (USD), с кешем на 2 мин.

    Не монета USDT: в UTA USDT-баланс уходит в минус, когда средства лежат
    в других монетах (30.10.2026: USDT −5.58 при equity $500) — по монете
    бот видел отрицательный депозит и молча блокировал все входы.
    """
    now = time.time()
    if (DEPOSIT_CACHE["value"] is not None and
            now - DEPOSIT_CACHE["ts"] < DEPOSIT_CACHE_TTL):
        return DEPOSIT_CACHE["value"]

    try:
        r = bybit("GET", "/v5/account/wallet-balance?accountType=UNIFIED")
        if r and r.get("retCode") == 0:
            acc = (r["result"].get("list") or [{}])[0]
            balance = float(acc.get("totalWalletBalance")
                            or acc.get("totalEquity") or 0)
            DEPOSIT_CACHE["value"] = balance
            DEPOSIT_CACHE["ts"] = now
            return balance
    except Exception as e:
        log_event(f"get_deposit error: {e}")

    if DEPOSIT_CACHE["value"] is not None:
        return DEPOSIT_CACHE["value"]
    return 0


def _score_multiplier(score: float) -> float:
    """Множитель маржи от скора (уверенность → больше маржа)."""
    multipliers = _p('score_multipliers', {
        8.5: 1.4, 7.5: 1.15, 6.5: 1.0, 5.5: 0.75
    })
    # Сортируем пороги по убыванию
    thresholds = sorted((float(k), v) for k, v in multipliers.items()
                        if isinstance(v, (int, float)))
    thresholds.sort(reverse=True)
    for threshold, mult in thresholds:
        if score >= threshold:
            return float(mult)
    return 0  # score ниже минимального порога


def _log_deposit_block(deposit: float, min_deposit: float) -> None:
    """Лог блокировки по депозиту с троттлингом (раз в час).

    Гейт срабатывает на каждого кандидата; без подавления events.log
    забивается сотнями идентичных строк, а watchdog получает счётчик
    «блокировок» из спама. Сигнал (депозит низкий) сохраняется, шум — нет.
    """
    global _DEPOSIT_LAST_LOG_TS
    now = time.time()
    if now - _DEPOSIT_LAST_LOG_TS < DEPOSIT_LOG_COOLDOWN:
        return
    _DEPOSIT_LAST_LOG_TS = now
    log_event(f"💸 Депозит ${deposit:.1f} < ${min_deposit} — входы заблокированы")


def calculate_margin(score: float, risk_pct: float | None = None) -> float:
    """
    Рассчитать маржу на позицию от % депозита.

    score:     5.5–10.0
    risk_pct:  % депозита в риске (None → из конфига или _FB_LONG_RISK)
    """
    if risk_pct is None:
        risk_pct = _p('long_risk_pct', _FB_LONG_RISK)

    mult = _score_multiplier(score)
    if mult <= 0:
        return 0

    deposit = get_deposit()
    min_deposit = _p('min_deposit', _FB_MIN_DEPOSIT)
    if deposit < min_deposit:
        _log_deposit_block(deposit, min_deposit)
        return 0

    max_pos = _p('max_positions', _FB_MAX_POSITIONS)
    min_margin = _p('min_margin', _FB_MIN_MARGIN)
    max_share = _p('max_position_share', _FB_MAX_SHARE)

    risk_budget = deposit * risk_pct
    base = risk_budget / max_pos
    margin = round(base * mult, 1)

    margin = max(margin, min_margin)
    cap = max(min_margin, risk_budget * max_share)
    margin = min(margin, cap)

    return margin


def margin_for_strategy(strategy: str, score: float = 5.5,
                        symbol: str | None = None, use_atr: bool = False) -> float:
    """
    Маржа под конкретную стратегию.

    strategy: 'long' | 'short' | 'reentry' | 'scalp' | 'mean_revert' | 'funding' | 'pump' | 'dca'
    symbol:   тикер для ATR-сайзинга (опционально)
    use_atr:  True → ATR-based расчёт вместо процентного (Фаза 4)
    """
    # Замки: серия стопов / остывание пары / пара без эджа. До расчёта маржи —
    # заблокированный вход не должен даже считаться. 0 = вход не открывать.
    try:
        from .protections import lock_reason
        _lock = lock_reason(symbol)
    except Exception as e:  # замки не должны ломать сайзинг (fail-open)
        _lock = None
        log_event(f'⚠️ protections lock_reason failed: {type(e).__name__}: {e}')
    if _lock:
        # Лог отдельно: сломанный логгер не должен отменять замок (fail-closed).
        try:
            from .protections import announce_lock
            announce_lock(symbol, _lock)
        except Exception as e:
            log_event(f'⚠️ protections: announce_lock сломался: {type(e).__name__}: {e}')
        return 0

    # ATR-режим
    if use_atr and symbol:
        result = atr_margin(symbol, score)
        if result.get('margin', 0) > 0:
            return _shadow_corr(symbol, result['margin'])
        # fallback к процентному если ATR не сработал

    strategy_risk = {
        'long':      _p('long_risk_pct', _FB_LONG_RISK),
        'short':     _p('long_risk_pct', _FB_LONG_RISK),
        'reentry':   _p('long_risk_pct', _FB_LONG_RISK),
        'dca':       _p('dca_risk_pct', _FB_DCA_RISK),
        'pump':      _p('pump_risk_pct', _FB_PUMP_RISK),
        'scalp':     _p('x10_risk_pct', _FB_X10_RISK),
        'mean_revert': _p('x10_risk_pct', _FB_X10_RISK),
        'funding':   _p('x10_risk_pct', _FB_X10_RISK),
    }

    risk_pct = strategy_risk.get(strategy, _p('long_risk_pct', _FB_LONG_RISK))
    return _shadow_corr(symbol, calculate_margin(score, risk_pct=risk_pct))


def _shadow_corr(symbol, margin):
    """Корреляция: только лог (shadow). Решение о входе НЕ меняется — Пётр запретил
    блокировать до 1-2 недель данных. Сломанный shadow не должен ломать сайзинг."""
    if symbol:
        try:
            check_correlation_shadow(symbol, margin)
        except Exception as e:
            log_event(f'⚠️ корреляция: shadow сломался: {type(e).__name__}: {e}')
    return margin


# ── ATR-based sizing (Фаза 4) ──────────────────────────────────

ATR_CACHE_FILE = Path.home() / '.local' / 'share' / 'bybit-ws' / 'atr_cache.json'
ATR_CACHE_TTL = 14400  # 4 часа


def _load_atr_cache() -> dict:
    try:
        if ATR_CACHE_FILE.exists():
            with open(ATR_CACHE_FILE) as f:
                return json.load(f)
    except Exception as e:
        log_event(f'⚠️ atr_cache: чтение {ATR_CACHE_FILE} не удалось: {type(e).__name__}: {e}')
    return {}


def _save_atr_cache(cache: dict):
    try:
        tmp = str(ATR_CACHE_FILE) + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(cache, f, indent=2)
        os.replace(tmp, str(ATR_CACHE_FILE))
    except Exception as e:
        log_event(f'⚠️ atr_cache: запись {ATR_CACHE_FILE} не удалась: {type(e).__name__}: {e}')


def get_atr(symbol: str, interval: str = 'D', period: int = 14) -> float | None:
    """Получить ATR с кешированием (4 часа).

    Args:
        symbol: e.g. DOTUSDT
        interval: D, 4h, 1h
        period: период ATR (default 14)

    Returns:
        float: ATR в долларах или None
    """
    cache = _load_atr_cache()
    cache_key = f'{symbol}_{interval}_{period}'
    entry = cache.get(cache_key, {})

    now = time.time()
    if entry.get('value') and now - entry.get('ts', 0) < ATR_CACHE_TTL:
        return entry['value']

    atr = fetch_atr(symbol, interval, period)
    if atr is not None and atr > 0:
        cache[cache_key] = {'value': atr, 'ts': now}
        _save_atr_cache(cache)

    return atr


def atr_margin(symbol: str, score: float = 5.5,
               side: str = 'Buy', interval: str = 'D',
               atr_mult: float | None = None, risk_per_trade: float | None = None,
               price: float | None = None, leverage: float | None = None,
               sl_clamp: tuple | None = None) -> dict:
    """ATR-осведомлённый расчёт маржи.

    Без `price`: margin = risk_per_trade (старое поведение, риск НЕ постоянный —
    риск сделки = notional × стоп%, то есть зависит от ATR).

    С `price` (и `leverage`) — риск-постоянный сайзинг (аудит #16):
        стоп% = clamp(atr×atr_mult/price, min, max)
        margin = risk_budget / (стоп% × leverage)
    Тогда риск сделки == risk_budget при любом ATR: спокойная монета (стоп 3%)
    получает позицию больше, волатильная (стоп 10%) — меньше, риск в $ один.

    Args:
        price, leverage: цена входа и плечо (нужны для риск-постоянного режима)
        sl_clamp: (min, max) стоп-дистанции, default — `position_sizing.atr_sl_min_pct/max_pct`
            (те же дефолты 3%/10%, что в `unified_sl._calc_default_sl`)

    Returns:
        dict: margin, atr, stop_distance, stop_pct (если есть price), …
        или {'margin': 0, 'error': '...'}
    """
    if atr_mult is None:
        atr_mult = _sl_cfg('atr_multiplier', 1.5)
    if risk_per_trade is None:
        risk_per_trade = _p('atr_risk_per_trade', 5.0)

    atr = get_atr(symbol, interval)
    if not atr or atr <= 0:
        return {'margin': 0, 'error': f'ATR недоступен для {symbol}'}

    stop_distance = atr * atr_mult
    margin = round(risk_per_trade, 1)
    out = {
        'margin': margin,
        'atr': atr,
        'atr_multiplier': atr_mult,
        'risk_per_trade': risk_per_trade,
        'stop_distance': round(stop_distance, 8),
        'method': 'atr',
    }

    if price and price > 0:
        lo, hi = sl_clamp or (_sl_cfg('min_pct', 0.03), _sl_cfg('max_pct', 0.10))
        stop_pct = max(lo, min(hi, stop_distance / price))
        out['stop_pct'] = round(stop_pct, 5)
        out['clamped'] = stop_pct != stop_distance / price
        lev = float(leverage) if leverage else 0.0
        if lev > 0:
            # margin = риск / (стоп% × плечо); min_margin — только нижняя граница
            margin = max(round(risk_per_trade / (stop_pct * lev), 1),
                         _p('min_margin', _FB_MIN_MARGIN))
            out['margin'] = margin
            out['method'] = 'atr_risk'
    return out


def suggest_qty(margin: float, price: float, leverage: float = 10,
                lot_step: float = 0.1) -> float:
    """По марже и цене посчитать qty для ордера.

    Args:
        margin: маржа в USDT
        price: текущая цена
        leverage: плечо (default 10x)
        lot_step: шаг лота (default 0.1)

    Returns:
        float: количество контрактов (0 — если позиция меньше шага лота)
    """
    if price <= 0:
        return 0
    usdt_qty = margin * leverage
    qty = math.floor(usdt_qty / price / lot_step) * lot_step
    # ponytail: возвращаем 0 при qty < lot_step — безопаснее, чем раздутая позиция
    if qty < lot_step:
        return 0
    return qty


# ═══════════════════════════════════════════════════
# Kelly fractional sizing (Фаза 7)
# ═══════════════════════════════════════════════════

KELLY_SYMBOL_STATS: dict[str, dict] = {}  # {symbol: {win_rate, avg_rr, trades}}
KELLY_FRACTION = 0.25  # Fractional Kelly: use 25% of full Kelly
KELLY_MIN_TRADES = 10  # Minimum trades before using Kelly stats
KELLY_DEFAULT_RISK = 0.20  # Fallback: 20% of deposit risk (LONG 3x)


def update_kelly_stats(symbol: str, win_rate: float, avg_rr: float,
                       trades: int):
    """Update per-symbol Kelly statistics from backtest/journal."""
    KELLY_SYMBOL_STATS[symbol] = {
        'win_rate': win_rate,
        'avg_rr': avg_rr,
        'trades': trades,
    }


def load_kelly_stats_from_backtest():
    """Load per-symbol stats from the backtesting module."""
    try:
        from .backtest import avg_rr_ratio, load_trade_history, win_rate
        trades = load_trade_history()
        by_symbol = {}
        for t in trades:
            sym = t['symbol']
            if sym not in by_symbol:
                by_symbol[sym] = []
            by_symbol[sym].append(t)

        for sym, sym_trades in by_symbol.items():
            if len(sym_trades) >= KELLY_MIN_TRADES:
                wr = win_rate(sym_trades)
                rr = avg_rr_ratio(sym_trades)
                update_kelly_stats(sym, wr, rr, len(sym_trades))

        loaded = len(KELLY_SYMBOL_STATS)
        if loaded > 0:
            log_event(f'📊 Kelly: loaded stats for {loaded} symbols')
    except Exception as e:
        log_event(f'⚠️ Kelly stats load error: {e}')


def kelly_fraction(win_rate: float, avg_rr: float) -> float:
    """Calculate Kelly fraction: f* = (p×b - q)/b.

    Args:
        win_rate: Win probability (0..1)
        avg_rr: Average win / average loss ratio

    Returns:
        Kelly fraction (negative = don't bet, 0..1 = fraction of bankroll)
    """
    if avg_rr <= 0 or win_rate <= 0:
        return 0.0

    p = win_rate
    b = avg_rr
    q = 1.0 - p

    f_star = (p * b - q) / b
    return f_star


def kelly_margin(symbol: str, deposit: float | None = None,
                 base_risk: float | None = None) -> dict:
    """Calculate position margin using Kelly criterion.

    Args:
        symbol: Trading symbol (e.g. 'LINKUSDT')
        deposit: Current deposit in USDT (auto-fetch if None)
        base_risk: Base risk fraction (default: KELLY_DEFAULT_RISK)

    Returns:
        {'margin': float, 'risk_pct': float, 'kelly_f': float,
         'method': 'kelly' | 'fallback', ...}
    """
    if deposit is None:
        deposit = get_deposit()
    if base_risk is None:
        base_risk = KELLY_DEFAULT_RISK

    stats = KELLY_SYMBOL_STATS.get(symbol)

    if not stats or stats['trades'] < KELLY_MIN_TRADES:
        # Fallback: use base risk
        margin = round(deposit * base_risk, 1)
        return {
            'margin': max(margin, _p('min_margin', _FB_MIN_MARGIN)),
            'risk_pct': base_risk,
            'kelly_f': None,
            'method': 'fallback',
            'reason': f'<{KELLY_MIN_TRADES} trades for {symbol}',
        }

    wr = stats['win_rate']
    rr = stats['avg_rr']
    f_star = kelly_fraction(wr, rr)
    f = f_star * KELLY_FRACTION  # Fractional Kelly: 25%

    if f <= 0:
        # Kelly says don't bet
        return {
            'margin': 0,
            'risk_pct': 0,
            'kelly_f': round(f_star, 4),
            'method': 'kelly_block',
            'reason': f'Kelly f*={f_star:.4f} ≤ 0 for {symbol} '
                      f'(WR={wr:.1%}, R:R={rr:.2f})',
        }

    # Cap Kelly risk to reasonable bounds
    max_risk = base_risk * 2.0  # Don't exceed 2x base risk even with good stats
    min_risk = base_risk * 0.5  # At least half of base risk if Kelly is positive
    risk_pct = max(min_risk, min(f, max_risk))

    margin = round(deposit * risk_pct, 1)
    margin = max(margin, _p('min_margin', _FB_MIN_MARGIN))

    return {
        'margin': margin,
        'risk_pct': round(risk_pct, 4),
        'kelly_f': round(f_star, 4),
        'kelly_fractional': round(f, 4),
        'method': 'kelly',
        'stats': {
            'win_rate': round(wr, 3),
            'avg_rr': round(rr, 2),
            'trades': stats['trades'],
        },
    }
