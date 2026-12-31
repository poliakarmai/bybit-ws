"""
Авто-SHORT по перегреву (BB Daily > 85%) + шлак-режим (дневной рост ≥80%).

Зеркало LONG-стратегии: когда цена перегрета — шорт с возвратом к Middle BB.

Фаза 9 (08.08.2026) — SHORT-оптимизация:
- max_loss_pct: 15% → 10% (раньше закрываем убыточные)
- max_hold_hours: 48 → 24 (не даём гнить)
- Добавлен time_based_sl: 12ч в убытке → market close
- Junk SL: 15% → 10% от маржи (жёстче лимит)

Фаза 9.1 (15.08.2026) — риск-фикс (дисбаланс avg_loss 2.7× avg_win):
- Junk-шорт: БЫЛО без SL + DCA-мартингейл на +100%/+120% → хвостовые убытки (STX -$104)
- СТАЛО: жёсткий SL +7% при входе (trading-stop), DCA-лесенка ОТКЛЮЧЕНА
- Причина: усреднение шорта против тренда = умножение убытка. SL режет хвост.

Правила:
- BB Daily > 85% (цена у Upper или выше)
- Все Tier'ы (S/A/B/C/D) — шортим любой перегрев
- One-way монеты исключены (там нельзя SHORT)

Tier A/B (обычный режим):
- Плечо 3x, маржа $10
- SL: +5% от входа (через trading-stop)
- TP: Middle BB (через takeProfit в trading-stop)
- ⚡ NEW: time_based_sl — если позиция в убытке >12ч → market close

Tier C/D — шлак-режим (Фаза 9.1):
- Дневной рост ≥ 80% — обязательный фильтр
- SL: +7% от входа (trading-stop, ставится сразу — Фаза 9.1)
- DCA-лесенка ОТКЛЮЧЕНА (был мартингейл +100%/+120%)
- max_loss_pct: 10% — hard market-close при убытке >10% маржи
- max_hold_hours: 24 — авто-закрытие через 24ч
- TP: Middle BB (reduceOnly limit Buy)

Общие:
- Макс 3 одновременных SHORT
- Кулдаун 2 часа на монету
- Блок при >80% SHORT (корреляция)
"""

import json
import math
import os
import time

from . import DATA_DIR, learn_position_idx, position_idx
from .alerts import add_alert, log_event
from .api import (
    account_wallet,
    bybit,
    fetch_orders,
    get_bb_data,
    set_leverage,
    verify_leverage,
)
from .config import Config

# WebSocket BB-кеш (Фаза 6) — feature flag BYBIT_WS_BB_ENABLED
_WS_BB_ENABLED = os.environ.get('BYBIT_WS_BB_ENABLED', '1') == '1'

# BB-кэш (TTL 30 мин) — убирает повторные kline-запросы в цикле скана (фикс таймаута check_auto_short)
_BB_CACHE = {}
_BB_CACHE_TTL = 1800.0  # 30 мин — Daily BB меняется раз в сутки


def _get_bb_ws(symbol, interval='D'):
    """Получить BB: сначала кэш → WS-кэш → fallback REST."""
    _key = (symbol, interval)
    _now = time.time()
    _c = _BB_CACHE.get(_key)
    if _c is not None and _now - _c[0] < _BB_CACHE_TTL:
        return _c[1]
    if _WS_BB_ENABLED:
        try:
            from .ws_client import get_bb as ws_get_bb
            from .ws_client import is_connected as ws_alive
            from .ws_client import is_stale as ws_stale
            if ws_alive() and not ws_stale(300):
                bb = ws_get_bb(symbol, interval)
                if bb and bb.get('upper', 0) > 0:
                    _BB_CACHE[_key] = (_now, bb)
                    return bb
        except Exception as e:
            log_event(f'WS BB fallback to REST for {symbol}: {e}')
    bb = get_bb_data(symbol, interval)
    if bb and bb.get('upper', 0) > 0:
        _BB_CACHE[_key] = (_now, bb)
    return bb
from .file_utils import safe_json_write
from .position_sizing import margin_for_strategy
from .state_db import db  # SQLite dual-write

SHORT_STATE_FILE = os.path.expanduser('~/.local/share/bybit-ws/short_positions.json')

# Фаза 6.8: Throttle «сухих» символов — если 3+ цикла подряд без входа → пропускать 30 мин
DRY_SPELL_THRESHOLD = 3       # после 3 холостых проверок — throttle
DRY_SPELL_COOLDOWN = 1800     # 30 минут пропуска

# Tier sets are built from config.tiers
def _get_tier_ab(cfg):
    """Build TIER_AB set from config tiers A + B."""
    return set(cfg.tiers.A) | set(cfg.tiers.B)

def _get_one_way(cfg):
    """Build ONE_WAY set from config tiers.one_way."""
    return set(cfg.tiers.one_way)


def _load_state():
    try:
        if os.path.exists(SHORT_STATE_FILE):
            with open(SHORT_STATE_FILE) as f:
                return json.load(f)
    except Exception as e:
        log_event(f'⚠️ auto_short: {e}')
    return {}


def _save_state(state):
    os.makedirs(os.path.dirname(SHORT_STATE_FILE), exist_ok=True)
    safe_json_write(SHORT_STATE_FILE, state)
    # Dual-write в SQLite
    for sym, data in state.items():
        try:
            db.save_short_state(sym, data)
        except Exception as e:
            log_event(f'⚠️ save_short_state({sym}): {e}')


def _get_lot_step(sym):
    try:
        data = bybit('GET', f'/v5/market/instruments-info?category=linear&symbol={sym}')
        instruments = data.get('result', {}).get('list', [])
        if instruments:
            return float(instruments[0].get('lotSizeFilter', {}).get('qtyStep', 0.1))
    except Exception as e:
        log_event(f'⚠️ auto_short: {e}')
    return 0.1


def _round_to_tick(price, sym):
    if price < 1:
        tick = 0.0001
    elif price < 10:
        tick = 0.001
    elif price < 100:
        tick = 0.01
    elif price < 1000:
        tick = 0.1
    else:
        tick = 1.0
    return round(price / tick) * tick


def _check_short_mtf(sym: str):
    """Фаза 4.3.1: проверить D/W/M конфлюенс для SHORT-сигнала.
    
    Возвращает dict с confluence info или None если нет данных (не фильтруем).
    Возвращает False если конфлюенс < min_tfs (фильтруем).
    min_tfs = 1 при TRENDING_DOWN (режимная скидка), иначе 2.
    """
    from .mtf_confirmation import check_confluence
    
    # ── Режимная скидка: TRENDING_DOWN → 1/3 достаточно ──
    min_tfs = 2
    try:
        import json as _json
        cache_file = os.path.join(DATA_DIR, 'lstm_regime_cache.json')
        if os.path.exists(cache_file):
            with open(cache_file) as f:
                regime_data = _json.load(f)
            regime = regime_data.get('regime', '')
            confidence = regime_data.get('confidence', 0)
            if regime == 'TRENDING_DOWN' and confidence >= 25:
                min_tfs = 1
    except Exception as e:
        log_event(f'⚠️ auto_short non-critical: {e}')
    
    try:
        conf = check_confluence(sym, 'SHORT')
        if conf is None:
            return None  # нет данных — не фильтруем
        if conf['confluence'] < min_tfs:
            log_event(
                f'🚫 MTF filter SHORT: {sym} confluence={conf["confluence"]}/3 '
                f'(min={min_tfs}/3, {conf["filter_reason"]})'
            )
            return False
        
        # ── Фаза 4.3.5: paper-трекинг конфлюенса ──
        try:
            from .confluence_paper import track_signal
            track_signal(sym, 'SHORT', 0, 0, conf['confluence'])
        except Exception as e:
            log_event(f'⚠️ confluence_paper SHORT {sym}: {e}')

        # ── Фаза 4.3.4: алерт при конфлюенсе 3/3 (ДО входа, с дедупликацией 30 мин) ──
        if conf['confluence'] == 3:
            from .alerts import add_alert as _add_alert
            _add_alert('CONFLUENCE',
                f'🔥 STRONG CONFLUENCE: {sym} SHORT D+W+M — '
                f'ручной вход или увеличенная позиция!'
            )
        
        return conf  # возвращаем полный dict для sizing
    except Exception as e:
        log_event(f'⚠️ MTF filter SHORT {sym}: {e}')
        return None  # ошибка — не блокируем вход
    
    
def _count_up_days(sym: str) -> int:
    """Считает количество последовательных дней РОСТА (для SHORT-скоринга)."""
    try:
        from .api import bybit as _bybit
        r = _bybit('GET', f'/v5/market/kline?category=linear&symbol={sym}&interval=D&limit=8')
        if r and r.get('retCode') == 0:
            candles = r['result'].get('list', [])
            closes = [float(c[4]) for c in reversed(candles)]
            up = 0
            for i in range(len(closes) - 1, 0, -1):
                if closes[i] > closes[i-1]:
                    up += 1
                else:
                    break
            return up
    except Exception as e:
        log_event(f'⚠️ count_up_days({sym}): {e}')
    return 0


def short_score_coin(sym: str, bb_data: dict, ticker: dict, is_junk: bool) -> dict:
    """9-метричный SHORT-скоринг (v1.0). Возвращает {score, breakdown, ...} или None.
    
    Метрики (0-50):
    1. BB score (0-15): высокая позиция на BB = хорошо для SHORT
    2. Volume score (0-10): оборот — ликвидность
    3. Up days (0-10): последовательные дни роста = перегретость
    4. Funding (0-5): нейтральный/отрицательный фандинг = хорошо для SHORT
    5. BB Width (0-5): умеренная волатильность
    6. Quality (0-5): позиция × ширина BB
    """
    if not bb_data:
        return None

    bb_pos = bb_data.get('bb_pos', 
        (float(ticker.get('lastPrice', 0)) - float(bb_data.get('lower', 0))) / 
        (float(bb_data.get('upper', 1)) - float(bb_data.get('lower', 0))) * 100 
        if float(bb_data.get('upper', 1)) != float(bb_data.get('lower', 0)) else 50)
    bb_width = bb_data.get('bb_width', 0)
    cur = float(ticker.get('lastPrice', bb_data.get('current', 0)))

    # 1. BB score (0-15) — зеркально LONG
    if bb_pos >= 90:      bb_score = 15
    elif bb_pos >= 75:    bb_score = 12
    elif bb_pos >= 60:    bb_score = 8
    elif bb_pos >= 40:    bb_score = 5
    elif bb_pos >= 25:    bb_score = 3
    else:                 bb_score = 1

    # Auto-skip: BB < 20% — неинтересно для SHORT
    if bb_pos < 20:
        return None

    # 2. Volume score (0-10) — как у LONG
    turnover = float(ticker.get('turnover24h', 0) or 0)
    if turnover < 1_000_000:
        return None
    if turnover > 500_000_000:     vol_score = 10
    elif turnover > 100_000_000:   vol_score = 8
    elif turnover > 50_000_000:    vol_score = 7
    elif turnover > 20_000_000:    vol_score = 6
    elif turnover > 10_000_000:    vol_score = 5
    elif turnover > 5_000_000:     vol_score = 4
    else:                          vol_score = 2

    # 3. Up days (0-10) — зеркально down_days
    up = _count_up_days(sym)
    if up >= 5:      up_score = 10
    elif up >= 3:    up_score = 8
    elif up >= 2:    up_score = 5
    elif up >= 1:    up_score = 3
    else:            up_score = 1

    # 4. Funding (0-5) — отрицательный фандинг = шортерам платят
    funding = float(ticker.get('fundingRate', 0) or 0)
    # Для SHORT: negative funding = отлично, neutral = хорошо, positive = penalty
    if funding < -0.0002:      fund_score = 5   # шортерам платят
    elif funding < -0.0001:    fund_score = 4
    elif abs(funding) < 0.00005: fund_score = 3  # нейтрально
    elif funding < 0.0001:     fund_score = 2
    elif funding < 0.0002:     fund_score = 1
    else:                      fund_score = 0   # дорогой фандинг для шорта

    # 5. BB Width / Volatility (0-5)
    if 3 <= bb_width <= 8:     vola_score = 5
    elif 1 <= bb_width < 3 or 8 < bb_width <= 15:    vola_score = 3
    else:                      vola_score = 1

    # 6. Quality score (0-5) — позиция × ширина, инвертировано
    quality = ((100 - bb_pos) / 100) * bb_width if bb_width > 0 else 3
    if quality <= 0.5:        qscore = 5
    elif quality <= 1.5:      qscore = 4
    elif quality <= 3.0:      qscore = 3
    elif quality <= 5.0:      qscore = 2
    else:                     qscore = 1

    # ── Бонус для JUNK: дневной памп добавляет очков ──
    bonus = 0
    bonus_label = ''
    if is_junk:
        chg_pct = float(ticker.get('price24hPcnt', 0) or 0)
        if chg_pct >= 1.5:     bonus = 8; bonus_label = f' Pump+{int(chg_pct*100)}%'
        elif chg_pct >= 1.0:   bonus = 5; bonus_label = f' Pump+{int(chg_pct*100)}%'
        elif chg_pct >= 0.8:   bonus = 3; bonus_label = f' Pump+{int(chg_pct*100)}%'

    # ── World Model (0-5): инвертировано для SHORT (отрицательный return = хорошо) ──
    wm_score = 0
    wm_label = ''
    if os.environ.get('BYBIT_WORLD_MODEL', '0') == '1':
        try:
            from .lstm_world_model import get_cached_world_prediction as _get_wm
            wm = _get_wm(sym)
            if wm:
                predicted_return = wm.get('predicted_return_pct')
                if predicted_return is not None:
                    if predicted_return < -0.5:
                        wm_score = 5; wm_label = f' WM+{wm_score}'
                    elif predicted_return <= 0.5:
                        wm_score = 3; wm_label = f' WM+{wm_score}'
                    else:
                        wm_score = 1; wm_label = f' WM+{wm_score}'
        except Exception as e:
            log_event(f'⚠️ world_model SHORT({sym}): {e}')

    total = bb_score + vol_score + up_score + fund_score + vola_score + qscore + bonus + wm_score

    return {
        'symbol': sym,
        'score': total,
        'max_score': (58 if is_junk else 50) + 5,
        'bb_pos': bb_pos,
        'bb_width': bb_width,
        'cur': cur,
        'breakdown': f'BB={bb_score} Vol={vol_score} Up={up_score} Fund={fund_score} Vola={vola_score} Q={qscore}{bonus_label}{wm_label}',
    }


def should_disable_short(window: int = 30, min_pf: float = 1.0,
                         stale_hours: "float | None" = None) -> bool:
    """Отключить авто-SHORT если PF на последних N закрытых SHORT-сделок < min_pf.

    ponytail: скользящее окно по closed_at DESC. < window сделок → не отключаем
    (мало данных). Ошибка чтения → fail-open (не блокируем торговлю).

    Stale-reset (фикс 10.10.2026): если последняя SHORT-сделка старше stale_hours,
    НЕ блокируем — иначе circular lock: guard глушит SHORT → новых SHORT-сделок нет →
    окно из 30 застывает → PF не меняется → блок навсегда. Порог настраивается через
    env BYBIT_SHORT_GUARD_STALE_HOURS.
    """
    try:
        if stale_hours is None:
            stale_hours = float(os.environ.get('BYBIT_SHORT_GUARD_STALE_HOURS', '24'))
        trades = db.get_trades(limit=window * 3)  # запас на LONG/ручные
        # side в trade_history = сторона ЗАКРЫТИЯ: 'Buy' закрывает SHORT (вход 'Sell'),
        # 'Sell' закрывает LONG. Фильтр по 'Sell' считал PF лонгов — баг 12.10.2026.
        shorts = [
            t for t in trades
            if t.get('side') == 'Buy' and not t.get('manual')
        ][:window]
        if len(shorts) < window:
            return False
        # Stale-reset: окно не двигалось stale_hours → даём SHORT шанс заново
        if stale_hours > 0:
            last_closed = max((t.get('closed_at') or 0) for t in shorts)
            if last_closed and (time.time() - last_closed) > stale_hours * 3600:
                return False
        gross_profit = sum(t.get('pnl') or 0 for t in shorts if (t.get('pnl') or 0) > 0)
        gross_loss = abs(sum(t.get('pnl') or 0 for t in shorts if (t.get('pnl') or 0) < 0))
        if gross_loss <= 0:
            return False  # нет убыточных → PF бесконечен
        return (gross_profit / gross_loss) < min_pf
    except Exception as e:
        log_event(f'⚠️ should_disable_short error: {e}')
        return False


def _short_prefilter(sym, last_price, state, now, *,
                     COOLDOWN, DRY_SPELL_THRESHOLD, DRY_SPELL_COOLDOWN,
                     MAX_SHORTS, active_shorts, n_actions):
    """P1 (строки 485–507): MAX_SHORTS, price, cooldown, dry-spell.

    Возврат: ``'break'`` | ``'continue'`` | ``'ok'``."""
    if active_shorts + n_actions >= MAX_SHORTS:
        return 'break'
    if last_price <= 0:
        return 'continue'
    # Проверка кулдауна
    if sym in state and now - state[sym].get('last_short_ts', 0) < COOLDOWN:
        log_event(f'🚫 auto_short: {sym} в кулдауне — пропускаю')
        return 'continue'
    # Фаза 6.8: Throttle dry spells — пропускаем «сухие» символы
    if sym in state:
        dry_count = state[sym].get('dry_spell_count', 0)
        dry_since = state[sym].get('dry_spell_since', 0)
        if dry_count >= DRY_SPELL_THRESHOLD and now - dry_since < DRY_SPELL_COOLDOWN:
            log_event(f'🚫 auto_short: {sym} dry-spell throttle ({dry_count} холостых) — пропускаю')
            return 'continue'
        if dry_since and now - dry_since >= DRY_SPELL_COOLDOWN:
            state[sym]['dry_spell_count'] = 0
            state[sym]['dry_spell_since'] = 0
    return 'ok'


def _short_tier_gates(sym, t, last_price, is_junk, *,
                      TIER_AB, BB_SHORT_THRESHOLD, JUNK_PUMP_THRESHOLD,
                      _weekly_uptrend, _wk_blocked, processed_syms, deadline,
                      actions):
    """P2 (строки 509–577): blacklist, BB, junk-tier, WK10, shadow, MTF, deadline.

    Возврат: ``'skip'`` | ``'break'`` | ``(bb, bb_pct, middle, mtf_conf)``."""
    # Перманентный blacklist: символы, в которые НЕ входить вообще (после крупных убытков и т.п.)
    from .symbol_blacklist import is_blacklisted as _is_blacklisted
    if _is_blacklisted(sym):
        log_event(f'🚫 auto_short: {sym} в blacklist — пропускаю')
        return 'skip'

    # Проверка BB

    # Проверка BB
    try:
        bb = _get_bb_ws(sym, 'D')
        if not bb:
            return 'skip'
        upper = float(bb.get('upper', 0))
        middle = float(bb.get('middle', 0))
        lower = float(bb.get('lower', 0))
        if upper <= 0 or upper == lower:
            return 'skip'
        bb_pct = (last_price - lower) / (upper - lower) * 100 if upper != lower else 0
    except Exception as e:
        log_event(f'⚠️ auto_short BB {sym}: {e}')
        return 'skip'

    processed_syms.add(sym)  # Фаза 6.8: символ прошёл BB — считаем проверенным

    # Early exit: если time budget исчерпан — не тратим время на threshold-проверки
    if time.time() > deadline:
        log_event(f'⏱️ check_auto_short: budget исчерпан на {sym} (кандидатов проверено, actions={len(actions)})')
        return 'break'

    # ── Шлак-режим: дневной рост ≥ 80% ──
    if is_junk:
        chg_pct = float(t.get('price24hPcnt', 0) or 0)
        if chg_pct < JUNK_PUMP_THRESHOLD:
            return 'skip'
        # BB тоже должен быть перегрет (но порог мягче — 70% вместо 85%)
        if bb_pct < 70:
            return 'skip'
    else:
        # Tier A/B — обычный фильтр BB
        if bb_pct < BB_SHORT_THRESHOLD:
            log_event(f'🚫 auto_short: {sym} BB={bb_pct:.0f}% < {BB_SHORT_THRESHOLD}% — пропускаю')
            return 'skip'

    # ── WK10-гейт: недельный бык → SHORT не даём (A/B-тир; junk — pump-fade рука) ──
    if not is_junk and _weekly_uptrend(sym):
        _wk_blocked.append(sym)
        return 'skip'

    # ── Shadow logger: фиксируем BB-кандидата + L2 imbalance (post-mortem мгновенных SL) ──
    try:
        from .shadow_logger import log_candidate
        log_candidate(sym, 'Sell', last_price, bb_pct=round(bb_pct, 1))
    except Exception as e:
        log_event(f'⚠️ auto_short non-critical: {e}')

    # ── Фаза 4.3.1: Multi-TF конфлюенс-фильтр для SHORT ──
    mtf_conf = _check_short_mtf(sym)
    if mtf_conf is False:
        return 'skip'

    # Проверка time budget — останавливаемся если подходим к таймауту
    if time.time() > deadline:
        log_event(f'⏱️ check_auto_short: budget исчерпан (обработано {len(actions)} входов)')
        return 'break'

    return (bb, bb_pct, middle, mtf_conf)


def _short_score_and_size(sym, bb, t, is_junk, last_price, middle, mtf_conf, *,
                          SHORT_MIN_SCORE, SHORT_LEVERAGE):
    """P3 (строки 579–612): score, vol-filter, margin, qty, price.

    Возврат: ``dict`` с полями ордера или ``None`` (пропуск)."""
    # ── Фаза 5.7: 9-метричный SHORT-скоринг ──
    short_sc = short_score_coin(sym, bb, t, is_junk)
    short_score = short_sc['score'] if short_sc else 35  # fallback: средний скор
    # ── Тормоз overtrading: вход только при высоком 9-метричном скоре ──
    if short_score < SHORT_MIN_SCORE:
        log_event(f'🚫 auto_short: {sym} score={short_score} < {SHORT_MIN_SCORE} — пропускаю (overtrading)')
        return None
    # Volatility filter: block high-vol symbols, scale margin (fail-open)
    from .volatility_filter import is_high_volatility, volatility_scale
    blocked, _ratio, reason = is_high_volatility(sym)
    if blocked:
        log_event(f'🚫 VOL-FILTER {sym}: {reason}')
        return None
    normalized_short = min(10, max(5, short_score / 5))  # 25→5, 50→10
    short_margin = margin_for_strategy('short', score=normalized_short, symbol=sym) * volatility_scale(sym)
    # ── Фаза 4.3.6: MTF-конфлюенс → бонус к позиции ──
    if isinstance(mtf_conf, dict):
        mtf_c = mtf_conf.get('confluence', 0)
        if mtf_c == 3:
            short_margin *= 1.5   # +50% при 3/3
        elif mtf_c == 2:
            short_margin *= 1.15  # +15% при 2/3
    if short_margin <= 0:
        return None
    usdt_qty = short_margin * SHORT_LEVERAGE
    qty_step = _get_lot_step(sym)
    qty = math.ceil(usdt_qty / last_price / qty_step) * qty_step
    # Round to qty_step decimals (fixes floating-point: 4.6000000000000005 → 4.6)
    qty_decimals = len(str(qty_step).split('.')[1]) if '.' in str(qty_step) else 0
    qty = round(qty, qty_decimals)
    if qty <= 0:
        return None

    # ── Фандинг (31.12.2026): обязательный фильтр входа — как в гейте LONG.
    # Если ставка ПРОТИВ шорта (положительная) и стоимость за hold > лимита —
    # не входим (тикер несёт fundingRate/fundingIntervalHour из /tickers).
    try:
        from .gate import FUNDING_COST_MAX_PCT, FUNDING_DEFAULT_HOLD_H, funding_cost_pct
        _fr = float(t.get('fundingRate') or 0)
        _fiv = float(t.get('fundingIntervalHour') or 8)
        _against, _fcost = funding_cost_pct(_fr, _fiv, SHORT_LEVERAGE,
                                            FUNDING_DEFAULT_HOLD_H, 'short')
        if _against and _fcost > FUNDING_COST_MAX_PCT:
            log_event(f'💸 ФАНДИНГ BLOCK {sym}: {_fcost:.2f}% маржи за '
                      f'{FUNDING_DEFAULT_HOLD_H:.0f}ч (rate {_fr * 100:+.4f}%/{_fiv:g}ч, '
                      f'{SHORT_LEVERAGE}x, лимит {FUNDING_COST_MAX_PCT:.1f}%)')
            return None
    except Exception as e:
        log_event(f'⚠️ auto_short funding check {sym}: {type(e).__name__}: {e}')
        return None  # fail-closed: без проверки фандинга не входим

    price = _round_to_tick(last_price, sym)
    tp_price = _round_to_tick(middle, sym)
    return {
        'qty': qty, 'price': price, 'tp_price': tp_price,
        'short_margin': short_margin, 'short_score': short_score,
        'short_sc': short_sc,
    }


def _short_place_and_record(sym, qty, price, tp_price, short_margin, short_score,
                            short_sc, bb_pct, bb, is_junk, t, mtf_conf,
                            state, now, _regime_name, positions, *,
                            ENTRY_OFFSET, SHORT_LEVERAGE, SL_PCT, SL_PCT_JUNK,
                            TIER_AB):
    """P4 (строки 616–878): pending-sell, funds, gates, order, trading-stop, state.

    ``try:`` остаётся в цикле ``check_auto_short``; внутри хелпера обёртки нет.
    Возврат: ``'placed'`` | ``'skip'``."""
    # Проверка: нет ли уже pending лимитного Sell на этот символ (дедупликация)
    try:
        all_orders = fetch_orders()
        if not isinstance(all_orders, dict):
            log_event(f'⚠️ Auto-SHORT {sym}: fetch_orders вернул не dict ({type(all_orders).__name__}), пропуск')
            return 'skip'
        pending_sells = [o for o in all_orders.values() if o.get('symbol') == sym
                         and o.get('side') == 'Sell' 
                         and o.get('orderStatus') == 'New'
                         and o.get('orderType') == 'Limit']
        if pending_sells:
            log_event(f'⏭️ Auto-SHORT {sym}: уже есть pending лимитка Sell, пропуск')
            return 'skip'
    except Exception as e:
        log_event(f'⚠️ Auto-SHORT {sym}: fetch_orders error, пропуск ({e})')
        return 'skip'

    # ── Проверка свободных средств перед отправкой ордера ──
    try:
        w = account_wallet()
        available_usdt = w['available'] if w else 0.0
        required = short_margin * 1.05
        if available_usdt < required:
            log_event(f'💰 LOW FUNDS SHORT {sym}: need ${required:.1f}, have ${available_usdt:.1f} — skipping')
            return 'skip'
    except Exception as e:
        log_event(f'⚠️ auto_short non-critical: {e}')

    # Orderbook imbalance filter для SHORT убран 03.12: counterfactual-валидация
    # (597 эпизодов) не нашла эджа (PF 0.8, градиента по imbalance нет) — порог 0.45
    # был шумом, а не сигналом. LONG-фильтр в auto_entry оставлен (эдж подтверждён).

    # ── Volume confirmation filter (28.06) ──
    try:
        from .volume_filter import volume_ok
        vol_ok, vol_reason = volume_ok(sym)
        if not vol_ok:
            log_event(f'📊 VOL BLOCK {sym}: {vol_reason}')
            return 'skip'
    except Exception as e:
        log_event(f'⚠️ auto_short non-critical: {e}')

    # ── Фаза 6.8: Cross-model entry judge (Nemotron) ──
    try:
        from .entry_judge import should_enter as judge_should_enter
        _est_sl = price * 1.03 if price > 0 else None  # SL на 3% выше для SHORT
        _limit_price = _round_to_tick(price * (1 + ENTRY_OFFSET), sym)
        can_enter, judge_reason = judge_should_enter(
            symbol=sym, side='Sell', score=short_score,
            bb_pos=bb_pct, entry_price=_limit_price,
            cur_price=price,
            sl_price=_est_sl,
            funding_rate=short_sc.get('funding', 0.0) if short_sc else 0.0,
            bb_lower=bb.get('lower', 0), bb_upper=bb.get('upper', 0),
            mtf_confluence=mtf_conf.get('confluence', 0) if isinstance(mtf_conf, dict) else 0,
        )
        if not can_enter:
            log_event(f'🧑‍⚖️ ENTRY JUDGE BLOCK SHORT {sym}: {judge_reason}')
            return 'skip'
    except Exception as e:
        log_event(f'⚠️ entry_judge short {sym}: {e}')
        return 'skip'  # fail-closed: при ошибке судьи — не входим

    # ── Symbol concentration check (28.06.2026) ──
    try:
        from .risk_manager import check_symbol_concentration
        conc_ok, conc_reason, _conc_pct = check_symbol_concentration(sym, short_margin, positions)
        if not conc_ok:
            log_event(f'⚠️ CONC BLOCK SHORT {sym}: {conc_reason}')
            return 'skip'
    except Exception as e:
        # fail-closed: без проверки концентрации не входим
        log_event(f'⚠️ CONC CHECK FAILED SHORT {sym}: {e} — вход заблокирован')
        return 'skip'

    # ── Корреляция для SHORT (enforce): блокировка при r>0.85 ──
    if positions:
        try:
            from .correlation import max_corr_with_open
            _mc, _csym = max_corr_with_open(sym, positions)
            if _mc > 0.85:
                log_event(f'🔗 CORR SHORT {sym}: r={_mc:+.2f} с {_csym} > 0.85 — вход заблокирован')
                return 'skip'
        except Exception as e:
            log_event(f'⚠️ CORR SHORT {sym}: {e}')

    # Лимитный SHORT: Sell выше рынка на +entry_offset% — ждём отскока для входа
    limit_price = _round_to_tick(price * (1 + ENTRY_OFFSET), sym)
    # ── Плечо стратегии на биржу ДО ордера (этап 2 аудита) ──
    set_leverage(sym, SHORT_LEVERAGE)
    order = None
    for pos_idx in (0, 1, 2):
        order = bybit('POST', '/v5/order/create', {
            'category': 'linear',
            'symbol': sym,
            'side': 'Sell',
            'orderType': 'Limit',
            'qty': str(qty),
            'price': str(limit_price),
            'positionIdx': pos_idx,
            'timeInForce': 'PostOnly',
            'orderLinkId': f'as_{sym.lower()}_{int(time.time())}',
        })
        if order and order.get('retCode') == 0:
            break
    if not order or order.get('retCode') != 0:
        log_event(f'⚠️ Auto-SHORT {sym}: ошибка — {order.get("retMsg","?") if order else "no response"}')
        return 'skip'
    # ── Сверка фактического плеча (mismatch → алерт) ──
    learn_position_idx(sym, pos_idx)
    verify_leverage(sym, SHORT_LEVERAGE)

    # ── Canary: маркируем SHORT-вход для матчинга при закрытии ──
    try:
        from bybit_ws.journal.self_learn import (
            mark_canary_entry,
            should_use_canary,
        )
        if should_use_canary():
            mark_canary_entry(sym, 'sell', time.time())
    except Exception as e:
        log_event(f'⚠️ auto_short non-critical: {e}')

    state_entry = {
        'last_short_ts': now,
        'entry_price': price,
        'qty': qty,
        'bb_pct': round(bb_pct, 1),
        'is_junk': is_junk,
    }

    # ── Телеметрия входа (17.09.2026): диагностика для trade_history при закрытии ──
    try:
        from bybit_ws.state_db import db as sync_db

        from .auto_entry import _calc_rsi as _calc_rsi_tel
        _rsi_tel = _calc_rsi_tel(sym)
        _reason = ('junk' if is_junk else 'tier_ab')
        _funding = (short_sc or {}).get('funding')
        _confluence = mtf_conf.get('confluence') if isinstance(mtf_conf, dict) else None
        sync_db.save_entry_diagnostic(
            sym, 'Sell',
            bb_pct=round(bb_pct, 1),
            rsi=_rsi_tel,
            entry_reason=_reason,
            score=short_score,
            regime=_regime_name,
            funding=_funding,
            confluence=_confluence,
        )
        # Открытая строка с телеметрией с первого дня (06.12.2026,
        # зеркало auto_entry.record_entry): score/regime раньше были NULL.
        sync_db.record_entry(
            symbol=sym, side='Sell', strategy='auto_short',
            entry_price=price, size=qty,
            bb_pct=round(bb_pct, 1), rsi=_rsi_tel,
            entry_reason=_reason,
            score=short_score, regime=_regime_name,
            funding=_funding, confluence=_confluence,
        )
    except Exception as e:
        log_event(f'⚠️ auto_short non-critical: {e}')

    # ── MTF-бонус (один раз, для обеих веток) ──
    mtf_bonus = ''
    if isinstance(mtf_conf, dict):
        c = mtf_conf.get('confluence', 0)
        mtf_bonus = f' | MTF:{c}/3'
        if c == 3: mtf_bonus += ' +50%'
        elif c == 2: mtf_bonus += ' +15%'

    if is_junk:
        # ── Фаза 9.1 риск-фикс: junk-шорт С SL при входе, БЕЗ DCA-мартингейла ──
        # Было: no_sl=True + DCA на +100%/+120% → хвостовые убытки (STX -$104, GRAM -$44).
        # Теперь: жёсткий SL +7% при входе. Усреднение против тренда отключено.
        chg_pct = float(t.get('price24hPcnt', 0) or 0)

        # SL + TP через trading-stop (атомарно, SL ставится сразу)
        sl_price = _round_to_tick(price * (1 + SL_PCT_JUNK), sym)
        ts_body = {
            'category': 'linear',
            'symbol': sym,
            'positionIdx': position_idx(sym, 'Sell'),
            'stopLoss': str(sl_price),
            'slTriggerBy': 'MarkPrice',
        }
        if tp_price < price:  # для шорта TP должен быть НИЖЕ входа
            ts_body['takeProfit'] = str(tp_price)
            ts_body['tpTriggerBy'] = 'MarkPrice'
        ts_resp = bybit('POST', '/v5/position/trading-stop', ts_body)
        ts_ok = bool(ts_resp) and ts_resp.get('retCode') == 0
        if not ts_ok:
            msg = ts_resp.get('retMsg', '?') if ts_resp else 'no response'
            log_event(f'⛔ TRADING-STOP {sym}: {msg} — позиция без SL/TP')
            add_alert('SL', f'⛔ {sym}: trading-stop отклонён ({msg})')
        # state не должен врать: no_sl=True, если биржа стоп не принял
        state_entry['no_sl'] = not ts_ok
        if ts_ok:
            state_entry['sl'] = sl_price
            state_entry['tp'] = tp_price
        state_entry['pump_pct'] = round(chg_pct * 100, 1)
        state_entry['dca_levels'] = []      # мартингейл отключён (риск-фикс)
        state_entry['dca_placed'] = []

        state[sym] = state_entry
        _save_state(state)

        msg = (f'🔴 SHORT JUNK {sym}: вход ${price:.6f} лимит ${limit_price:.6f} ×{qty} ({SHORT_LEVERAGE}x) | '
               f'score={short_score} памп +{chg_pct*100:.0f}% | SL ${sl_price:.4f} (+{SL_PCT_JUNK*100:.0f}%) | TP ${tp_price:.6f}{mtf_bonus}')
        add_alert('ENTRY', msg)
        log_event(msg)
        return 'placed'

    else:
        # ── Tier A/B: SL отложен на 20 мин (23.06.2026), TP сразу ──
        sl_pct = SL_PCT_JUNK if sym not in TIER_AB else SL_PCT
        # ── self-learn: canary/symbol sl_pct (в % → доля) переопределяет конфиг, с guard ──
        try:
            from .journal.self_learn import get_canary_param, get_symbol_params
            _sl = get_symbol_params(sym, 'sl_pct', None)
            _sl = get_canary_param('sl_pct', _sl, symbol=sym, side='sell')
            if isinstance(_sl, (int, float)) and 0 < _sl <= 30:
                sl_pct = _sl / 100.0
        except Exception as e:
            log_event(f'⚠️ auto_short non-critical: {e}')
        sl_price = _round_to_tick(price * (1 + sl_pct), sym)

        # TP ставим сразу, SL — через trading-stop без stopLoss
        ts_body = {
            'category': 'linear',
            'symbol': sym,
            'positionIdx': position_idx(sym, 'Sell'),
        }
        if tp_price < price:  # для шорта TP должен быть НИЖЕ входа
            ts_body['takeProfit'] = str(tp_price)
            ts_body['tpTriggerBy'] = 'MarkPrice'
        
        # Фаза 11 C3: SL ставим СРАЗУ для всех (Tier A/B тоже).
        # Было: Tier A/B → no_sl=True, SL «через 20 мин» через auto_sl —
        # но auto_sl в async-цикле не вызывается, позиция висела без SL.
        ts_body['stopLoss'] = str(sl_price)
        ts_body['slTriggerBy'] = 'MarkPrice'
        ts_resp = bybit('POST', '/v5/position/trading-stop', ts_body)
        ts_ok = bool(ts_resp) and ts_resp.get('retCode') == 0
        if not ts_ok:
            msg = ts_resp.get('retMsg', '?') if ts_resp else 'no response'
            log_event(f'⛔ TRADING-STOP {sym}: {msg} — позиция без SL/TP')
            add_alert('SL', f'⛔ {sym}: trading-stop отклонён ({msg})')
        state_entry['no_sl'] = not ts_ok
        if ts_ok:
            state_entry['sl'] = sl_price
            state_entry['tp'] = tp_price

        state[sym] = state_entry
        _save_state(state)

        sl_note = '⏳SL-20min' if state_entry.get('no_sl') else f'SL ${sl_price:.4f} (+{sl_pct*100:.0f}%)'
        msg = (f'🔴 SHORT {sym}: вход ${price:.6f} лимит ${limit_price:.6f} ×{qty} ({SHORT_LEVERAGE}x) | '
               f'score={short_score} BB={bb_pct:.0f}% | {sl_note} | '
               f'TP ${tp_price:.4f}{mtf_bonus}')
        add_alert('ENTRY', msg)
        log_event(msg)
        return 'placed'


def check_auto_short(positions):
    """Сканировать перегретые монеты и ставить SHORT.
    Вызывается каждые 10 циклов (5 мин)."""
    cfg = Config()

    # ── Фаза 5.4: проверка режимного флага SHORT ──
    from . import REGIME_SHORT_ENABLED
    if not REGIME_SHORT_ENABLED:
        log_event('🚫 REGIME_AUTO: SHORT отключён по режиму рынка')
        return []

    # ── Режим-телеметрия (06.12.2026): имя режима для record_entry. ──
    try:
        from .auto_entry import _get_regime_params
        _regime_name = _get_regime_params()[1]
    except Exception:
        _regime_name = None
    # ── Режим-гейт wk10 (06.12.2026): глобальный TRENDING_UP-гейт ЗАМЕНЁН на
    # пер-симольный weekly SMA10 (short_wk10_tight, бумага: bear +93.21% / bull
    # +22.53% / oos +83.55%; глобальный гейт обнулял bull — short_always −60.5%).
    # Недельный бык (посл. закрытая неделя ≥ SMA10 пред. 10 недель) → SHORT символя
    # блока в цикле кандидатов. Жарк обходит гейт: pump-fade — отдельная рука (Z6:
    # сделка EVAA 7× была внутри недельного быка — гейт обрезал бы лучшую сделку).

    ONE_WAY = _get_one_way(cfg)
    TIER_AB = _get_tier_ab(cfg)
    BANNED = set(cfg.risk.get('banned_symbols', []))
    BB_SHORT_THRESHOLD = cfg.strategy.short.bb_threshold
    SHORT_LEVERAGE = cfg.strategy.short.leverage
    SL_PCT = cfg.strategy.short.sl_tier_ab
    SL_PCT_JUNK = cfg.strategy.short.sl_tier_cd
    MAX_SHORTS = cfg.strategy.short.max_positions
    SHORT_MIN_SCORE = getattr(cfg.strategy.short, 'min_score', 40)
    # ── self-learn: canary min_score для SHORT (default = из конфига) ──
    try:
        from .journal.self_learn import get_canary_param
        SHORT_MIN_SCORE = get_canary_param('min_score', SHORT_MIN_SCORE, side='sell')
    except Exception as e:
        log_event(f'⚠️ auto_short non-critical: {e}')
    COOLDOWN = cfg.strategy.short.cooldown_seconds
    ENTRY_OFFSET = cfg.strategy.short.entry_offset
    JUNK_PUMP_THRESHOLD = getattr(cfg.strategy, 'junk', None)
    if JUNK_PUMP_THRESHOLD is not None:
        JUNK_PUMP_THRESHOLD = getattr(JUNK_PUMP_THRESHOLD, 'daily_pump_threshold', 0.80)
    else:
        JUNK_PUMP_THRESHOLD = getattr(cfg.strategy.short, 'junk_daily_pump_threshold', 0.80)

    state = _load_state()
    now = time.time()
    deadline = now + 75  # time budget — не дольше 75с (внешний timeout=90с в main_async)

    # Считаем текущие SHORT (в позиции + в стейте)
    active_shorts = sum(1 for p in positions.values()
                        if isinstance(p, dict) and p.get('side') == 'Sell')
    live_syms = set(positions.keys()) if isinstance(positions, dict) else set()

    if active_shorts >= MAX_SHORTS:
        return []

    actions = []
    processed_syms = set()  # Фаза 6.8: трекинг для dry spell
    _wk_blocked = []  # WK10-гейт: один лог на скан (урок судьи)

    # Получаем топ-80 тикеров
    try:
        data = bybit('GET', '/v5/market/tickers?category=linear')
        if not data or data.get('retCode') != 0:
            return actions
        tickers = data['result'].get('list', [])
    except Exception as e:
        log_event(f'⚠️ auto_short: tickers API error: {e}')
        return actions

    # Сортируем по обороту, берём кандидатов (все Tier'ы, кроме one-way)
    tickers.sort(key=lambda t: float(t.get('turnover24h', 0) or 0), reverse=True)
    candidates = [t for t in tickers[:80]
                  if t['symbol'] not in ONE_WAY
                  and t['symbol'] not in live_syms
                  and t['symbol'] not in BANNED]

    # ── WK10-гейт (short_wk10_tight, валидирован на бумаге 06.12.2026) ──
    def _weekly_uptrend(sym, n=10):
        """Закрытие ПОСЛЕДНЕЙ ЗАКРЫТОЙ недели vs SMA(n) предыдущих n недель.
        Bybit kline = новые первыми: [0] = текущая (незакрытая) неделя, [1] = посл. закрытая.
        True = недельный бык → SHORT блока. Fail-open: нет истории/ошибка → None."""
        try:
            data = bybit('GET', f'/v5/market/kline?category=linear&symbol={sym}&interval=W&limit={n + 5}')
            kl = (data or {}).get('result', {}).get('list') or []
            if len(kl) < n + 2:
                return None
            closes = [float(row[4]) for row in kl]
            return closes[1] >= sum(closes[2:2 + n]) / n
        except Exception as e:
            log_event(f'⚠️ auto_short weekly {sym}: {e}')
            return None

    for t in candidates:
        sym = t['symbol']
        last_price = float(t.get('lastPrice', 0) or 0)

        pf = _short_prefilter(
            sym, last_price, state, now,
            COOLDOWN=COOLDOWN, DRY_SPELL_THRESHOLD=DRY_SPELL_THRESHOLD,
            DRY_SPELL_COOLDOWN=DRY_SPELL_COOLDOWN,
            MAX_SHORTS=MAX_SHORTS, active_shorts=active_shorts,
            n_actions=len(actions))
        if pf == 'break':
            break
        if pf == 'continue':
            continue

        is_junk = sym not in TIER_AB  # Tier C/D = шлак

        tg = _short_tier_gates(
            sym, t, last_price, is_junk,
            TIER_AB=TIER_AB, BB_SHORT_THRESHOLD=BB_SHORT_THRESHOLD,
            JUNK_PUMP_THRESHOLD=JUNK_PUMP_THRESHOLD,
            _weekly_uptrend=_weekly_uptrend, _wk_blocked=_wk_blocked,
            processed_syms=processed_syms, deadline=deadline,
            actions=actions)
        if tg == 'skip':
            continue
        if tg == 'break':
            break
        bb, bb_pct, middle, mtf_conf = tg

        # Шорт! Рассчитываем параметры
        sizing = _short_score_and_size(
            sym, bb, t, is_junk, last_price, middle, mtf_conf,
            SHORT_MIN_SCORE=SHORT_MIN_SCORE, SHORT_LEVERAGE=SHORT_LEVERAGE)
        if sizing is None:
            continue

        try:
            result = _short_place_and_record(
                sym, sizing['qty'], sizing['price'], sizing['tp_price'],
                sizing['short_margin'], sizing['short_score'],
                sizing['short_sc'], bb_pct, bb, is_junk, t, mtf_conf,
                state, now, _regime_name, positions,
                ENTRY_OFFSET=ENTRY_OFFSET, SHORT_LEVERAGE=SHORT_LEVERAGE,
                SL_PCT=SL_PCT, SL_PCT_JUNK=SL_PCT_JUNK, TIER_AB=TIER_AB)
            if result == 'placed':
                actions.append(sym)
        except Exception as e:
            log_event(f'⚠️ Auto-SHORT {sym}: исключение — {e}')

    # ── WK10-гейт: сводка (один лог на скан — урок судьи) ──
    if _wk_blocked:
        log_event(f'🌙 WK10: {len(_wk_blocked)} перегретых A/B-кандидатов лишились SHORT '
                  f'(недельный бык): {", ".join(_wk_blocked[:5])}')

    # Фаза 6.8: Dry spell tracking — символы без входов получают штраф
    action_syms = set(actions)
    for sym in processed_syms:
        if sym not in state:
            state[sym] = {}
        if sym in action_syms:
            # Был вход → сброс dry spell
            state[sym]['dry_spell_count'] = 0
            state[sym]['dry_spell_since'] = 0
        else:
            # Нет входа → инкремент dry spell
            state[sym]['dry_spell_count'] = state[sym].get('dry_spell_count', 0) + 1
            if not state[sym].get('dry_spell_since'):
                state[sym]['dry_spell_since'] = now
    if processed_syms:
        _save_state(state)

    return actions



def check_junk_dca(positions):
    """Проверить открытые шлак-шорты: DCA-уровни + max_loss + max_hold.

    Вызывается каждые 10 циклов вместе с check_auto_short."""
    cfg = Config()
    # Читаем junk-параметры из strategy.junk (с фоллбеком на старые ключи strategy.short)
    junk_cfg = getattr(cfg.strategy, 'junk', None)
    MAX_LOSS_PCT = getattr(junk_cfg, 'max_loss_pct', 10) / 100 if junk_cfg is not None else 0.10  # Фаза 9: 15→10
    MAX_HOLD_HOURS = getattr(junk_cfg, 'max_hold_hours', 24) if junk_cfg is not None else 24  # Фаза 9: 48→24
    TIME_SL_HOURS = getattr(junk_cfg, 'time_sl_hours', 6) if junk_cfg is not None else 6  # Фаза 9: time-based SL (04.10: 12→6ч)

    state = _load_state()
    now = time.time()
    actions = []

    for sym, entry in list(state.items()):
        if not entry.get('is_junk'):
            continue

        # Если позиции нет в снапшоте — НЕ трогаем стейт.
        # Фаза 11 C3: флаг 'entered' нигде не выставляется (всегда False), поэтому
        # старая ветка «позиция закрылась → del state» не срабатывала никогда.
        # Очистку закрытых символов делает _clean_pump_state (main_async).
        if sym not in positions:
            continue

        pos = positions[sym]
        if not isinstance(pos, dict) or pos.get('side') != 'Sell':
            continue

        entry_price = entry.get('entry_price', 0)
        if entry_price <= 0:
            continue

        mark_price = float(pos.get('mark', 0) or 0)
        if mark_price <= 0:
            continue

        # ── Hard SL check (абсолютный уровень, +25% от входа) ──
        hard_sl = entry.get('hard_sl', 0)
        if hard_sl > 0 and mark_price >= hard_sl:
            try:
                _close_junk_position(sym, pos)
                pnl_pct = (mark_price - entry_price) / entry_price * 100
                msg = (f'🛑 HARD-SL JUNK {sym}: +{pnl_pct:.1f}% > hard SL ${hard_sl:.6f} | '
                       f'вход ${entry_price:.6f} → выход ${mark_price:.6f}')
                add_alert('STOP', msg)
                log_event(msg)
                actions.append(sym)
                del state[sym]
                _save_state(state)
            except Exception as e:
                log_event(f'⚠️ Junk-HardSL {sym}: ошибка — {e}')
            continue

        # ── Max loss check (hard stop) ──
        margin_used = float(pos.get('positionIM', pos.get('margin', 0)) or 0)
        unrealised_pnl = float(pos.get('unrealisedPnl', pos.get('upnl', 0)) or 0)

        if margin_used > 0 and unrealised_pnl < 0:
            loss_pct = abs(unrealised_pnl) / margin_used
            if loss_pct > MAX_LOSS_PCT:
                # Hard stop — закрываем по рынку
                try:
                    _close_junk_position(sym, pos)
                    msg = (f'🛑 STOP JUNK {sym}: убыток -{loss_pct*100:.1f}% > лимит {MAX_LOSS_PCT*100:.0f}% | '
                           f'вход ${entry_price:.6f} → выход ${mark_price:.6f} | PnL ${unrealised_pnl:+.2f}')
                    add_alert('STOP', msg)
                    log_event(msg)
                    actions.append(sym)
                    del state[sym]
                    _save_state(state)
                except Exception as e:
                    log_event(f'⚠️ Junk-STOP {sym}: ошибка — {e}')
                continue

        # ── Time-based SL (Фаза 9): позиция в убытке > TIME_SL_HOURS → закрыть ──
        entry_ts = entry.get('last_short_ts', entry.get('entered_ts', 0))
        if entry_ts > 0 and unrealised_pnl < 0:
            from .time_exit import normalize_open_ts
            held_hours = (now - normalize_open_ts(entry_ts)) / 3600
            if held_hours > TIME_SL_HOURS:
                try:
                    _close_junk_position(sym, pos)
                    msg = (f'⏱ TIME-SL JUNK {sym}: {held_hours:.0f}ч в убытке > {TIME_SL_HOURS}ч | '
                           f'вход ${entry_price:.6f} → выход ${mark_price:.6f} | PnL ${unrealised_pnl:+.2f}')
                    add_alert('STOP', msg)
                    log_event(msg)
                    actions.append(sym)
                    del state[sym]
                    _save_state(state)
                except Exception as e:
                    log_event(f'⚠️ Time-SL {sym}: ошибка — {e}')
                continue

        # ── Max hold hours check ──
        if entry_ts > 0 and unrealised_pnl <= 0:
            from .time_exit import normalize_open_ts
            held_hours = (now - normalize_open_ts(entry_ts)) / 3600
            if held_hours > MAX_HOLD_HOURS and unrealised_pnl <= 0:
                try:
                    _close_junk_position(sym, pos)
                    msg = (f'⏰ TIMEOUT JUNK {sym}: {held_hours:.0f}ч > {MAX_HOLD_HOURS}ч лимит | '
                           f'выход ${mark_price:.6f} | PnL ${unrealised_pnl:+.2f}')
                    add_alert('STOP', msg)
                    log_event(msg)
                    actions.append(sym)
                    del state[sym]
                    _save_state(state)
                except Exception as e:
                    log_event(f'⚠️ Junk-Timeout {sym}: ошибка — {e}')
                continue

        # ── DCA levels — ОТКЛЮЧЕНЫ (Фаза 9.1 риск-фикс) ──
        # Мартингейл на шорте против тренда = источник хвостовых убытков.
        # Позиция теперь закрывается по SL +7%, а не наращивается DCA.
        # DCA-блок удалён; см. Фазу 9.1 в check_auto_short.

    return actions


# ── Time-based SL for regular SHORT positions (Фаза 9) ──

def check_short_time_sl(positions: dict) -> list[str]:
    """
    Закрыть SHORT-позиции которые висят в убытке > N часов.
    Фаза 9: ключевая причина avg_loss=$12.58 — позиции гниют.
    """
    import time as _time

    from .alerts import add_alert as _alert
    from .alerts import log_event as _log
    from .api import place_order as _close_order

    SHORT_TIME_SL_HOURS = 6  # закрыть если >6ч в убытке (04.10: 12→6ч)
    actions = []
    now = _time.time()

    for sym, pos in positions.items():
        if not isinstance(pos, dict) or pos.get('side') != 'Sell':
            continue

        unrealised = pos.get('unrealisedPnl', 0)
        if unrealised >= 0:
            continue  # в прибыли — не трогаем

        # Check entry timestamp — opened_at/entry_ts (внутренний timestamp открытия позиции).
        # НЕ createdTime: оно = время ПЕРВОГО входа в символ, а не текущей позиции (pitfall #14).
        entry_ts = pos.get('openTime') or pos.get('opened_at') or pos.get('entry_ts')
        if not entry_ts:
            continue
        try:
            entry_ts = float(entry_ts)
        except (ValueError, TypeError):
            continue

        from .time_exit import normalize_open_ts
        held_hours = (now - normalize_open_ts(entry_ts)) / 3600

        if held_hours > SHORT_TIME_SL_HOURS:
            try:
                # Market close: Sell (close SHORT) = Buy side
                _close_order(sym, 'Buy', 'Market', pos.get('size', 0), reduce_only=True, position_idx=pos.get('positionIdx', 0))
                msg = (f'⏱ TIME-SL SHORT {sym}: {held_hours:.0f}ч в убытке > {SHORT_TIME_SL_HOURS}ч | '
                       f'PnL ${unrealised:+.2f} | причина: SHORT-оптимизация Фаза 9')
                _alert('STOP', msg)
                _log(msg)
                actions.append(sym)
            except Exception as e:
                _log(f'⚠️ Time-SL SHORT {sym}: ошибка — {e}')

    return actions


def _close_junk_position(sym, pos):
    """Закрыть шлак-позицию по рынку."""
    size = float(pos.get('size', 0))
    if size <= 0:
        return
    idx = int(pos.get('positionIdx', 0))
    try:
        order = bybit('POST', '/v5/order/create', {
            'category': 'linear', 'symbol': sym, 'side': 'Buy',
            'orderType': 'Market', 'qty': str(size),
            'positionIdx': idx, 'timeInForce': 'IOC',
            'reduceOnly': True,
        })
        if order.get('retCode') == 0:
            return
    except Exception as e:
        log_event(f'⚠️ auto_short close_short({sym}): {e}')
