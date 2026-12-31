"""Авто-вход по 9-метричному скорингу (v4.0)."""
import fcntl
import json
import os
import time
from decimal import ROUND_FLOOR, Decimal

from . import (
    BYBIT_CLI,
    DATA_DIR,
    MAX_POSITION_VALUE,
    learn_position_idx,
    position_idx,
    safe_run,
)
from .alerts import add_alert, log_event
from .api import (
    account_wallet,
    bybit,
    get_bb_data,
    place_order,
    set_leverage,
    verify_leverage,
)
from .config import Config
from .file_utils import safe_json_write
from .position_sizing import margin_for_strategy
from .universe import (  # noqa: F401 — AUTO_ENTRY_WATCH реэкспорт
    AUTO_ENTRY_WATCH,
    scan_universe,
)
from .ws_client import get_kline as _ws_kline

# WebSocket BB-кеш (Фаза 6) — feature flag BYBIT_WS_BB_ENABLED
_WS_BB_ENABLED = os.environ.get('BYBIT_WS_BB_ENABLED', '1') == '1'

# Рука bandit, выбранная на текущем скане: (sym, side) -> (regime, arm_idx).
# Заполняется при скоринге, забирается при успешном входе для record_arm_assignment.
_SCAN_ARMS = {}


def _get_bb_ws(symbol, interval='D'):
    """Получить BB: сначала WS-кеш, fallback на REST."""
    if _WS_BB_ENABLED:
        try:
            from .ws_client import get_bb as ws_get_bb
            from .ws_client import is_connected as ws_alive
            from .ws_client import is_stale as ws_stale
            if ws_alive() and not ws_stale(300):
                bb = ws_get_bb(symbol, interval)
                if bb and bb.get('lower', 0) > 0:
                    return bb
        except Exception as e:
            log_event(f'⚠️ auto_entry: BB fallback: {type(e).__name__}: {e}')
    return get_bb_data(symbol, interval)

COOLDOWN_FILE = os.path.join(DATA_DIR, 'cooldown.json')
MIN_SCORE = 25  # порог для авто-входа (макс. score = 55: bb15+vol10+down10+fund5+vola5+q5+wm5)

# ── Anti-overtrading / anti-chasing guard'ы ──
MAX_DAILY_TRADES = 6      # дневной лимит LONG-входов (overtrading-защита)
CHASE_PCT = 3.0           # блок входа, если монета выросла >3%
CHASE_LOOKBACK = 5        # ...за последние 5 дневных свечей
# Потолок входа от рынка (доля): лимитка не дальше 1% от бида. Решение владельца
# 28.12.2026 после filled=6/placed=163 за 7 суток при потолке 3%; env переопределяет.
_ENTRY_MAX_SLIP_DEFAULT = 0.01
_daily_entries = {'date': '', 'count': 0}
_FUNDING_CACHE: dict = {}  # bulk-снимок fundingRate, TTL 120с


def _count_today_entries() -> int:
    """Счётчик LONG-входов за сегодня (in-memory, сброс при смене даты)."""
    global _daily_entries
    today = time.strftime('%Y-%m-%d')
    if _daily_entries['date'] != today:
        _daily_entries = {'date': today, 'count': 0}
    return _daily_entries['count']
ML_ENABLED = os.getenv('BYBIT_ML_ENABLED', '1') == '1'  # фича-флаг: отключить весь ML

# ── Фаза 5.4: LSTM-режим → адаптивные параметры ──
REGIME_PARAMS = {
    'TRENDING_UP':   {'min_score': 15, 'entry_discount': 0.97, 'sl_tightness': 0.91, 'aggression': 1.2},
    'TRENDING_DOWN': {'min_score': 25, 'entry_discount': 0.93, 'sl_tightness': 0.95, 'aggression': 0.6},
    'RANGING':       {'min_score': 20, 'entry_discount': 0.95, 'sl_tightness': 0.93, 'aggression': 1.0},
    'HIGH_VOL':      {'min_score': 30, 'entry_discount': 0.90, 'sl_tightness': 0.96, 'aggression': 0.4},
    'LOW_VOL':       {'min_score': 20, 'entry_discount': 0.96, 'sl_tightness': 0.92, 'aggression': 1.0},
    'CHOPPY':        {'min_score': 30, 'entry_discount': 0.92, 'sl_tightness': 0.94, 'aggression': 0.5},
    'NEUTRAL':       {'min_score': 20, 'entry_discount': 0.95, 'sl_tightness': 0.93, 'aggression': 1.0},
}

_regime_cache = {'params': REGIME_PARAMS['NEUTRAL'], 'regime': 'NEUTRAL', 'conf': 50, 'ts': 0}
REGIME_CACHE_TTL = 3600  # 1 час
# Порог доверия к прогнозу режима — тот же, что у lstm_regime (один источник).
try:
    from .lstm_regime import REGIME_MIN_CONFIDENCE
except Exception:  # torch/models недоступны — берём дефолт из той же переменной окружения
    REGIME_MIN_CONFIDENCE = int(os.getenv('BYBIT_REGIME_MIN_CONFIDENCE', '60'))


def _get_regime_params():
    """
    Адаптивные параметры для текущего рыночного режима.
    LSTM (5.4) → fallback regime.py.
    """
    global _regime_cache
    now = time.time()
    if now - _regime_cache['ts'] < REGIME_CACHE_TTL:
        return _regime_cache['params'], _regime_cache['regime'], _regime_cache['conf']

    regime = 'NEUTRAL'
    confidence = 50

    try:
        from .lstm_regime import get_cached_prediction, predict_regime
        data = predict_regime()
        if not data:
            data = get_cached_prediction()
        if data:
            regime = data.get('regime', 'NEUTRAL')
            confidence = data.get('confidence', 50)
    except Exception as e:
        log_event(f'⚠️ check_regime LSTM: {e}')

    if regime == 'NEUTRAL':
        try:
            from .regime import check_regime
            data = check_regime()
            regime = data.get('regime', 'NEUTRAL')
            confidence = data.get('confidence', 50)
        except Exception as e:
            log_event(f'⚠️ check_regime fallback: {e}')

    params = REGIME_PARAMS.get(regime, REGIME_PARAMS['NEUTRAL'])
    # Та же политика, что у lstm_regime.apply_confidence_gate: ниже порога доверия
    # прогноз не применяется вообще. Иначе conf=34% «TRENDING_UP» режет min_score
    # до 15 и поднимает aggression до 1.2 — входы по мусорному прогнозу (30.11.2026).
    if confidence < REGIME_MIN_CONFIDENCE:
        params = REGIME_PARAMS['NEUTRAL']
    _regime_cache = {'params': params, 'regime': regime, 'conf': confidence, 'ts': now}
    return params, regime, confidence

# ── Фаза 5.2: Per-symbol оптимальные параметры ──
PER_SYMBOL_CONFIG = {}
PER_SYMBOL_CONFIG_FILE = os.path.join(DATA_DIR, 'per_symbol_optimal.json')


def _load_per_symbol_config():
    global PER_SYMBOL_CONFIG
    # 1. Загружаем per_symbol_optimal.json (от optimize_params.py)
    try:
        if os.path.exists(PER_SYMBOL_CONFIG_FILE):
            with open(PER_SYMBOL_CONFIG_FILE) as f:
                PER_SYMBOL_CONFIG = json.load(f)
    except Exception as e:
        log_event(f'⚠️ per-symbol config load: {e}')

    # 2. Загружаем Optuna-параметры (Фаза 5.2 — optuna_tuner.py)
    _load_optuna_config()


def _load_optuna_config():
    """Загрузить Optuna-параметры и смержить в PER_SYMBOL_CONFIG."""
    try:
        from .optuna_tuner import is_optuna_enabled, load_optuna_params
        if is_optuna_enabled():
            optuna_params = load_optuna_params()
            if optuna_params:
                for sym, params in optuna_params.items():
                    if sym not in PER_SYMBOL_CONFIG:
                        PER_SYMBOL_CONFIG[sym] = {}
                    # Optuna-параметры переопределяют существующие
                    PER_SYMBOL_CONFIG[sym].update({
                        'optuna_bb_period': params.get('bb_period'),
                        'optuna_bb_std_mult': params.get('bb_std_mult'),
                        'optuna_sl_pct': params.get('sl_pct'),
                        'optuna_tp_pct': params.get('tp_pct'),
                        'optuna_min_score': params.get('min_score'),
                    })
                log_event(f'📊 Optuna: загружено {len(optuna_params)} символов из optuna_params.json')
    except Exception as e:
        log_event(f'⚠️ Optuna config load: {e}')


def _get_symbol_param(sym: str, key: str, default):
    """Получить параметр для символа: per-symbol → global default."""
    sym_config = PER_SYMBOL_CONFIG.get(sym, {})
    return sym_config.get(key, default)


_load_per_symbol_config()  # загружаем при импорте


def _filter_by_mtf_confluence(scored: list, direction: str) -> list:
    """Фаза 4.3.1: фильтровать сигналы без D/W/M конфлюенса (≥2/3)."""
    from .mtf_confirmation import check_confluence

    filtered = []
    for s in scored:
        sym = s['symbol']
        conf = check_confluence(sym, direction)
        if conf is None:
            # Нет данных D-TF → блокируем (не пускаем слепые входы)
            from .alerts import log_event
            log_event(f'🚫 MTF nodata: {sym} {direction} — нет данных D-TF, вход заблокирован')
            continue
        if conf['approved']:
            s['mtf'] = conf
            filtered.append(s)

            # ── Фаза 4.3.5: paper-трекинг конфлюенса ──
            try:
                from .confluence_paper import track_signal
                cur = s.get('cur', 0)
                track_signal(sym, direction, cur, cur,
                           conf['confluence'], s.get('score'))
            except Exception as e:
                log_event(f'⚠️ confluence_paper {sym} {direction}: {e}')

            # ── Фаза 4.3.4: алерт при конфлюенсе 3/3 (ДО входа, с дедупликацией 30 мин) ──
            if conf['confluence'] == 3:
                from .alerts import add_alert as _add_alert
                _add_alert('CONFLUENCE',
                    f'🔥 STRONG CONFLUENCE: {sym} {direction} D+W+M (score={s["score"]}/{s["max_score"]})'
                )
        else:
            from .alerts import log_event
            log_event(
                f'🚫 MTF filter: {sym} {direction} score={s["score"]} '
                f'confluence={conf["confluence"]}/3 ({conf["filter_reason"]})'
            )
    return filtered


def _load_cooldown():
    if os.path.exists(COOLDOWN_FILE):
        try:
            with open(COOLDOWN_FILE) as f:
                return json.load(f)
        except Exception as e:
            log_event(f'⚠️ auto_entry: {e}')
    return {}


def record_sl_hit(sym: str):
    """Ставит символу метку «сработал стоп-лосс» в файле кулдауна.

    Читает текущий словарь кулдаунов (`_load_cooldown()`), записывает в него
    `sym -> time.time()` и сохраняет целиком через `safe_json_write` в
    `COOLDOWN_FILE` (строка 244). Это влияет на последующие входы: другие
    ветки читают тот же файл, чтобы не входить в символ сразу после стопа.
    Реальные ордера и `state.db` не затрагиваются.

    Возвращает None. Причуда: ошибка записи не пробрасывается — она ловится
    и уходит в `log_event` (строка 246), так что «метка поставлена» и
    «диск не записался» снаружи неразличимы, и бот может снова войти
    в символ, который только что стопнулся. Метка хранится в памяти только
    на время вызова и не ограничена по количеству символов — чистка не здесь.
    """
    cd = _load_cooldown()
    cd[sym] = time.time()
    try:
        safe_json_write(str(COOLDOWN_FILE), cd)
    except Exception as e:
        log_event(f'⚠️ auto_entry: {e}')


def _parse_ticker_line(line: str) -> dict:
    """Парсит строку `bybit tickers`: `  1 BTCUSDT  $73656.100000  51,607  $3,819,640,447`.

    Разбор по смыслу, не по числу колонок: ранг может отсутствовать, `$` и
    запятые в числах, между ценой и объёмом бывает колонка изменения за 24ч.
    Символ — первая нечисловая колонка, turnover24h — последняя.
    ponytail: формат CLI живёт вне репо — если снова поменяется, парсер вернёт {}
    и скан молча умрёт; живой формат держит tests/test_auto_entry_parse.py.
    """
    parts = line.strip().split()
    if len(parts) < 4:
        return {}
    if parts[0].startswith(('#', '-')):  # шапка/разделитель вывода CLI — не данные
        return {}
    try:
        off = 1 if parts[0].isdigit() else 0

        def num(s: str) -> float:
            """Превращает число из вывода CLI в `float`, снимая `$` и запятые.

            Локальный помощник `_parse_ticker_line`: `'$3,819,640,447'` →
            `3819640447.0`. Нужен потому, что `bybit tickers` печатает суммы
            с разделителями тысяч и знаком валюты, а `float()` такое не берёт.

            Причуда: `None` и пустую строку не обрабатывает — падает
            `AttributeError`/`ValueError`, перехват остаётся на вызывающем
            (`_parse_ticker_line` ловит `ValueError` целиком). Проценты,
            пробелы и прочие символы не вычищаются.
            """
            return float(s.replace('$', '').replace(',', ''))

        return {
            'symbol': parts[off],
            'last': num(parts[off + 1]),
            'turnover24h': num(parts[-1]),
            'fundingRate': 0.0,  # bybit-cli tickers не показывает funding, берём из REST
        }
    except Exception as e:
        log_event(f'⚠️ ticker_parse({line[:60]}): {e}')  # line, не sym: в сигнатуре только line
        return {}


# ── Учёт входа по ФАКТУ исполнения (22.12.2026) ──
# До этого запись в trade_history и дневной счётчик шли в момент ПОСТАНОВКИ
# лимитки (retCode 0). Лимитка PostOnly живёт до 2ч и снимается по TTL:
# 12 ордеров за 1.5 суток при 0 исполнений дали 6/6 дневного лимита и
# остановили торговлю. Теперь постановка пишет только pending, а строка
# входа рождается в settle_pending_entries() по факту fill.
PENDING_ENTRIES = os.path.join(DATA_DIR, 'pending_entries.json')


def _load_pending_entries() -> dict:
    """pending-входы: orderLinkId -> контекст входа. Битый файл = пусто."""
    try:
        with open(PENDING_ENTRIES, encoding='utf-8') as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_pending_entries(pending: dict) -> None:
    try:
        safe_json_write(PENDING_ENTRIES, pending)
    except Exception as e:
        log_event(f'⚠️ pending_entries: {type(e).__name__}: {e}')


def add_pending_entry(order_link_id: str, payload: dict) -> None:
    """Запомнить поставленную лимитку — вход запишется только по филлу."""
    pending = _load_pending_entries()
    pending[order_link_id] = payload
    _save_pending_entries(pending)


def order_rejected(state: dict) -> bool:
    """Ордер, принятый с retCode 0, но отбитый биржей?

    PostOnly-лимитка, которая пересекает спред, приходит с retCode 0 и тут же
    отменяется: orderStatus=Cancelled, rejectReason=EC_PostOnlyWillTakeLiquidity
    (ONDOUSDT 22.12.2026 00:01:04). Раньше это писалось как «Авто-вход».

    ВАЖНО: у нормального живого ордера rejectReason = 'EC_NoError' (не пустой!).
    Первая версия считала любой непустой rejectReason отказом и 22.12 в 04:21
    заблокировала живой NEARUSDT-ордер как «EC_NoError — вход не открыт».
    """
    if not isinstance(state, dict) or not state:
        return False
    status = state.get('orderStatus') or ''
    if status in ('New', 'PartiallyFilled', 'Filled'):
        return False
    if status in ('Cancelled', 'Rejected', 'Deactivated'):
        # отмена без исполнения — это не вход (TTL-снятие / PostOnly-режект)
        return float(state.get('cumExecQty') or 0) <= 0
    rej = (state.get('rejectReason') or '').strip()
    return rej not in ('', 'EC_NoError')


def _order_state(symbol: str, order_id: str = '', order_link_id: str = '') -> dict:
    """Статус ордера с биржи: realtime (New/Cancelled), иначе history (Filled)."""
    q = f'&orderId={order_id}' if order_id else (f'&orderLinkId={order_link_id}' if order_link_id else '')
    for base in ('/v5/order/realtime', '/v5/order/history'):
        r = bybit('GET', f'{base}?category=linear&symbol={symbol}{q}')
        if not isinstance(r, dict) or r.get('retCode') != 0:
            continue
        lst = (r.get('result') or {}).get('list') or []
        if lst:
            return lst[0]
    return {}


def settle_pending_entries(now_ts: float | None = None) -> list:
    """Сверить pending-входы с биржей: fill → trade_history, cancel → мимо.

    Дневной счётчик входов растёт только здесь — по исполненному ордеру,
    а не по постановке. Возвращает список сообщений для лога.
    """
    pending = _load_pending_entries()
    if not pending:
        return []
    now_ts = time.time() if now_ts is None else now_ts
    msgs, keep = [], {}
    for link, p in pending.items():
        sym = p.get('symbol')
        if not sym:
            continue
        state = _order_state(sym, order_link_id=link)
        exec_qty = float((state or {}).get('cumExecQty') or 0)
        avg = float((state or {}).get('avgPrice') or 0)
        status = (state or {}).get('orderStatus') or ''
        if exec_qty > 0 and avg > 0:
            try:
                from bybit_ws.state_db import db as sync_db
                sync_db.record_entry(
                    symbol=sym, side=p.get('side', 'Buy'),
                    strategy=p.get('strategy', 'bollinger_grid'),
                    entry_price=avg, size=exec_qty,
                    bb_pct=p.get('bb_pct'), rsi=p.get('rsi'),
                    entry_reason=p.get('entry_reason'), score=p.get('score'),
                    regime=p.get('regime'), funding=p.get('funding'),
                    confluence=p.get('confluence'),
                )
                sync_db.save_entry_diagnostic(
                    sym, p.get('side', 'Buy'),
                    bb_pct=p.get('bb_pct'), rsi=p.get('rsi'),
                    entry_reason=p.get('entry_reason'), score=p.get('score'),
                    min_score=p.get('min_score'), regime=p.get('regime'),
                    funding=p.get('funding'), confluence=p.get('confluence'),
                    leverage=p.get('leverage'), margin=p.get('margin'),
                )
            except Exception as e:
                log_event(f'⚠️ settle {sym}: запись входа: {type(e).__name__}: {e}')
            _count_today_entries()
            _daily_entries['count'] = int(_daily_entries.get('count', 0)) + 1
            msgs.append(f'✅ Вход подтверждён: {sym} {exec_qty} шт @ ${avg} ({link})')
            continue
        if status in ('Cancelled', 'Rejected', 'Deactivated'):
            reason = (state or {}).get('cancelType') or (state or {}).get('rejectReason') or 'cancelled'
            msgs.append(f'⚪ Лимитка {sym} снята без исполнения ({reason}) — вход не зачтён')
            continue
        if now_ts - float(p.get('ts') or 0) > 24 * 3600:
            msgs.append(f'⚠️ Лимитка {sym} старше 24ч — убрана из pending')
            continue
        keep[link] = p
    if msgs or keep != pending:
        _save_pending_entries(keep)
    return msgs


def _open_entry_symbols() -> set:
    """Символы с уже висящей лимиткой на вход (снапшот orders.json)."""
    try:
        from . import ORDERS_SNAPSHOT
        from .snapshot import load_json
        snap = load_json(ORDERS_SNAPSHOT) or {}
        return {o['symbol'] for o in snap.values()
                if o.get('symbol')
                and o.get('status') in ('New', 'PartiallyFilled')
                and o.get('kind') in ('LIMIT_ENTRY', 'OTHER')}
    except Exception:
        return set()


def _funding_rate(sym: str):
    """Funding rate из bulk-снимка всех тикеров (TTL 120с).

    Раньше был отдельный REST на каждый символ: 46 запросов за скан, ~20-30с
    впустую — данные и так приходят одним ответом /v5/market/tickers.
    """
    global _FUNDING_CACHE
    now = time.time()
    if not _FUNDING_CACHE or now - _FUNDING_CACHE.get('ts', 0) > 120:
        r = bybit('GET', '/v5/market/tickers?category=linear')
        if r and r.get('retCode') == 0:
            _FUNDING_CACHE = {
                'ts': now,
                'map': {t['symbol']: float(t.get('fundingRate') or 0)
                        for t in r['result'].get('list', [])},
                # Интервал фандинга (часы) — нужен гейту для стоимости удержания;
                # у части инструментов поля нет → дефолт 8ч (см. gate.py).
                'interval': {t['symbol']: float(t.get('fundingIntervalHour') or 0)
                             for t in r['result'].get('list', [])},
            }
    return _FUNDING_CACHE.get('map', {}).get(sym)


def _funding_info(sym: str) -> tuple:
    """(rate, interval_h) из того же bulk-кеша, что `_funding_rate`.

    rate — None, если символа нет в снимке; interval_h — None, если биржа
    не отдала fundingIntervalHour (гейт подставит свой дефолт).
    """
    rate = _funding_rate(sym)
    iv = (_FUNDING_CACHE.get('interval') or {}).get(sym) or None
    return rate, iv


def _count_down_days(sym: str) -> int:
    """Считает количество последовательных дней падения.

    Сначала WS-кеш (прогревается при коннекте), REST — только если кеша нет.
    46 символов × REST-запрос на скан давали ~30с чистой латентности.
    """
    klines = None
    try:
        klines = _ws_kline(sym, 'D')
    except Exception as e:
        log_event(f'⚠️ count_down_days WS ({sym}): {e}')
    if not klines or len(klines) < 2:
        try:
            r = bybit('GET', f'/v5/market/kline?category=linear&symbol={sym}&interval=D&limit=8')
            if r and r.get('retCode') == 0:
                klines = [[0, 0, 0, 0, float(c[4]), 0] for c in reversed(r['result'].get('list', []))]
        except Exception as e:
            log_event(f'⚠️ count_down_days({sym}): {e}')  # kline parse error — return 0
    if not klines or len(klines) < 2:
        return 0

    closes = [k[4] for k in klines][-8:]
    down = 0
    for i in range(len(closes) - 1, 0, -1):
        if closes[i] < closes[i-1]:
            down += 1
        else:
            break
    return down

def _calc_rsi(sym: str, period: int = 14) -> float:
    """RSI(14) по дневным свечам (телеметрия). 50 при неудаче.

    Свечи берём из WS-кеша — 46 символов × REST давали ~9с на цикл,
    а кеш уже содержит 100 дневных свечей с прогрева.
    """
    try:
        klines = _ws_kline(sym, 'D')
        if klines and len(klines) >= period + 1:
            closes = [k[4] for k in klines][-(period + 1):]
            gains = losses = 0
            for i in range(1, len(closes)):
                diff = closes[i] - closes[i - 1]
                if diff > 0:
                    gains += diff
                else:
                    losses += abs(diff)
            if losses == 0:
                return 100.0
            rs = gains / losses
            return round(100 - (100 / (1 + rs)), 1)
    except Exception as e:
        log_event(f'⚠️ rsi WS ({sym}): {e}')
    try:
        data = bybit('GET', f'/v5/market/kline?category=linear&symbol={sym}&interval=D&limit={period + 5}')
        if not data or data.get('retCode') != 0:
            return 50.0
        candles = data['result'].get('list', [])
        if len(candles) < period + 1:
            return 50.0
        # candles are newest-first from API; reverse to oldest-first
        closes = [float(c[4]) for c in reversed(candles[:period + 1])]
        gains = 0
        losses = 0
        for i in range(1, period + 1):
            diff = closes[i] - closes[i - 1]
            if diff > 0:
                gains += diff
            else:
                losses += abs(diff)
        if losses == 0:
            return 100.0
        rs = (gains / period) / (losses / period)
        return round(100 - (100 / (1 + rs)), 1)
    except Exception:
        return 50.0



def full_score_coin(sym: str, bb_data: dict, ticker_line: str) -> dict:
    """9-метричный LONG-скоринг (v4.0). Возвращает {score, breakdown, ...} или None если не подходит."""
    if not bb_data:
        return None

    bb_pos = bb_data['bb_pos']
    bb_width = bb_data.get('bb_width', 0)
    cur = bb_data['cur']

    # 1. BB score (0-15)
    if bb_pos <= 10:    bb_score = 15
    elif bb_pos <= 25:  bb_score = 12
    elif bb_pos <= 40:  bb_score = 8
    elif bb_pos <= 60:  bb_score = 5
    elif bb_pos <= 75:  bb_score = 3
    else:               bb_score = 1

    # Auto-skip: BB > 80% — неинтересно
    if bb_pos > 80:
        return None

    # 2. Volume score (0-10)
    t = _parse_ticker_line(ticker_line)
    turnover = t.get('turnover24h', 0)
    if turnover < 1_000_000:
        return None  # слишком мелкий
    if turnover > 500_000_000:    vol_score = 10
    elif turnover > 100_000_000:  vol_score = 8
    elif turnover > 50_000_000:   vol_score = 7
    elif turnover > 20_000_000:   vol_score = 6
    elif turnover > 10_000_000:   vol_score = 5
    elif turnover > 5_000_000:    vol_score = 4
    else:                         vol_score = 2

    # 3. Down days (0-10)
    down = _count_down_days(sym)
    if down >= 5:     down_score = 10
    elif down >= 3:   down_score = 8
    elif down >= 2:   down_score = 5
    elif down >= 1:   down_score = 3
    else:             down_score = 1

    # 4. Funding (0-5) — один bulk-запрос на весь скан вместо 46 поштучных
    fund_score = 3  # default если не получили
    try:
        funding = _funding_rate(sym)
        if funding is not None:
            abs_f = abs(funding)
            if abs_f < 0.00005:        fund_score = 5
            elif abs_f < 0.0001:       fund_score = 4
            elif abs_f < 0.0002:       fund_score = 3
            elif abs_f < 0.0004:       fund_score = 2
            else:                      fund_score = 0
    except Exception as e:
        log_event(f'⚠️ funding_parse({sym}): {e}')  # funding rate parse error — default score 3

    # 5. BB Width / Volatility (0-5)
    if 3 <= bb_width <= 8:    vola_score = 5
    elif 1 <= bb_width < 3 or 8 < bb_width <= 15:   vola_score = 3
    else:                     vola_score = 1

    # 6. Quality score (0-5) — позиция на BB × ширина
    quality = (bb_pos / 100) * bb_width
    if quality <= 0.5:       qscore = 5
    elif quality <= 1.5:     qscore = 4
    elif quality <= 3.0:     qscore = 3
    elif quality <= 5.0:     qscore = 2
    else:                    qscore = 1

    # 7. World Model score (0-5) — предсказание close на t+1 (кешированное)
    world_model_score = 0
    world_predicted_return = None
    if os.environ.get('BYBIT_WORLD_MODEL', '0') == '1':
        try:
            from .lstm_world_model import get_cached_world_prediction as _get_wm
            wm_cache = _get_wm(sym)
            if wm_cache:
                world_predicted_return = wm_cache.get('predicted_return_pct')
                wm_cache.get('regime')
                if world_predicted_return is not None:
                    if world_predicted_return > 0.5:
                        world_model_score = 5
                    elif world_predicted_return >= -0.5:
                        world_model_score = 3
                    else:
                        world_model_score = 1
        except Exception as e:
            log_event(f'⚠️ world_model({sym}): {e}')

    total = bb_score + vol_score + down_score + fund_score + vola_score + qscore + world_model_score

    # ── Фаза 5.1: ML Gate — фильтр вместо бленда ──
    # ── Фаза 5.3: A/B-тестирование — группа B пропускает ML Gate ──
    import time as _time
    signal_id = f"{sym}:{int(_time.time())}:{total}"
    ml_passed = True
    ml_prob = None
    ml_info_extra = ''
    ab_group = None
    gate_details = None
    try:
        from .ab_test import assign_variant as _assign_variant
        # Группа назначается здесь и переиспользуется при записи сделки: раньше
        # звали несуществующий assign_group → ImportError глотался except'ом ниже,
        # и ML-гейт не работал вообще ни на одном сигнале.
        ab_group = _assign_variant(sym, 'Buy', total)

        if ab_group == 'A' and ML_ENABLED:
            # Группа A + ML_ENABLED: ML Gate (RF + опционально DSPy).
            # ML_ENABLED=0 отключает ВЕСЬ ML, включая ML Gate — иначе ab_test
            # fallback 'A' вызывал ml_gate_pass в обход флага и шумел 'joblib не установлен'.
            from .ml_scorer import DSPY_ENABLED as _dspy_en
            from .ml_scorer import combined_gate, ml_gate_pass
            signal_data = {
                'score': total / 5,
                'price': cur,
                'lower_bb': bb_data['lower'],
                'upper_bb': bb_data['upper'],
                'middle_bb': bb_data['middle'],
                'entry': bb_data['lower'] * 0.98,
                'timeframe': 'D',
                'mode': 'long',
                # DSPy-признаки (из сигнала)
                'pnl_pct': 0.0,  # неизвестно до закрытия
                'price_change_pct': 0.0,
                'is_long': 1,
                'side_num': 1,
                'strategy_type': 3,  # long
                'abs_pnl': 0.0,
                'size': 1.0,
            }
            if _dspy_en:
                # DSPy + RF комбинированный гейт
                ml_passed, gate_details = combined_gate(signal_data)
                ml_prob = gate_details.get('rf_prob')
                if gate_details.get('dspy_score') is not None:
                    ml_info_extra = f' DSPy={gate_details["dspy_score"]:.1f}'
                else:
                    ml_info_extra = ''
            else:
                ml_passed, ml_prob = ml_gate_pass(signal_data)
                ml_info_extra = ''
        # else: группа B — пропускаем без ML Gate (ml_passed уже True)
    except Exception as e:
        # Тип исключения в логе обязателен: ImportError тут глотал весь ML-гейт
        # молча — в логе было «cannot import name», но никто не читал.
        log_event(f'⚠️ ml_gate({sym}): {type(e).__name__}: {e}')

    if not ml_passed:
        # Логируем причину блокировки — какой гейт не прошёл
        reason_parts = []
        if gate_details:
            rf_ok = gate_details.get('rf_passed', True)
            dspy_ok = gate_details.get('dspy_passed', True)
            if not rf_ok:
                rf_val = gate_details.get('rf_prob', '?')
                reason_parts.append(f'RF={rf_val}')
            if not dspy_ok:
                dspy_val = gate_details.get('dspy_score', '?')
                reason_parts.append(f'DSPy={dspy_val}')
        else:
            reason_parts.append(f'RF={ml_prob:.2f}' if ml_prob is not None else 'RF=?')
        log_event(f'⛔ ML Gate BLOCKED {sym}: {", ".join(reason_parts)}')
        return None  # ML gate: не входить

    ml_info = f' ML={ml_prob:.2f}' if ml_prob is not None else ''
    ml_info += ml_info_extra
    ab_info = f' AB={ab_group}' if ab_group else ''

    return {
        'symbol': sym,
        'score': total,
        'max_score': 55,
        'bb_pos': bb_pos,
        'bb_width': bb_width,
        'cur': cur,
        'signal_id': signal_id,
        'ab_group': ab_group,
        'ml_prob': ml_prob,
        'world_model_score': world_model_score,
        'world_predicted_return': world_predicted_return,
        'breakdown': f'BB={bb_score} Vol={vol_score} Down={down_score} Fund={fund_score} Vola={vola_score} Q={qscore} WM={world_model_score}{ml_info}{ab_info}',
    }


def _apply_corr_sizing(margin: float, qty: float, corr_sizer: float, price: float, lev: int, sym: str):
    """Корреляционный сайзинг: при r>0.70 corr_sizer=0.5 режет и маржу, и количество.

    Раньше corr_sizer считался и логировался («size ×0.5»), но к размеру не
    применялся — позиция открывалась полной. Возвращает (margin, qty); qty=None —
    если после урезания размер меньше minOrderQty.
    """
    if corr_sizer >= 1.0 or price <= 0:
        return margin, qty
    margin *= corr_sizer
    return margin, _qty_by_step(sym, margin * lev / price)


def _strategy_leverage(side='Buy'):
    """Плечо стороны из конфига стратегии (long/short). Дефолт 3 — как в config.py."""
    strat = Config().strategy.long if side == 'Buy' else Config().strategy.short
    return int(strat.get('leverage', 3))


def _qty_by_step(sym, qty: float):
    """qty, усечённый до qtyStep символа. None — если меньше minOrderQty.

    Раньше qty = ceil(...) давал целые монеты: BTCUSDT в вотчлисте → «1 BTC»
    на $5 маржи (пруф 10.11: 0.0002 → 1.0). Лимиты берём у того же хелпера,
    что auto_tp (fail-closed, без молчаливых дефолтов).
    """
    try:
        from .auto_tp import _get_qty_limits
        step, min_qty = _get_qty_limits(sym)
    except Exception:
        return None
    if not step or not min_qty:
        return None
    # Decimal: str(1e-05) не содержит точки, а float-деление теряет шаг
    # (0.0003 / 0.0001 = 2.9999... → floor дал бы 0.0002).
    step_d, min_d = Decimal(str(step)), Decimal(str(min_qty))
    steps = (Decimal(str(qty)) / step_d).to_integral_value(rounding=ROUND_FLOOR)
    q = steps * step_d
    return float(q) if q >= min_d else None


def _floor_to_step(raw_qty: float, step):
    """qty, усечённый до qtyStep, БЕЗ проверки minOrderQty (None при step=None).

    Нужен только для лога: `_qty_by_step` отдаёт None и теряет число, а строке
    STREAK SIZE нужен сам флор — иначе в логе «пропущен» без масштаба.
    """
    if not step:
        return None
    step_d = Decimal(str(step))
    steps = (Decimal(str(raw_qty)) / step_d).to_integral_value(rounding=ROUND_FLOOR)
    return float(steps * step_d)


def _qty_limits_for_message(sym: str, raw_qty: float):
    """(step, min_qty, floored_qty) для сообщения о пропуске (None вместо падений)."""
    try:
        from .auto_tp import _get_qty_limits
        step, min_qty = _get_qty_limits(sym)
    except Exception:
        return None, None, None
    return step, min_qty, _floor_to_step(raw_qty, step)


def apply_entry_leverage(sym, side='Buy'):
    """Единая точка применения плеча перед авто-входом: конфиг → set-leverage.

    Возвращает запрошенное плечо (его же надо сверять после входа).
    """
    lev = _strategy_leverage(side)
    set_leverage(sym, lev)
    return lev


def _resolve_long_idx(pos_data, sym: str) -> int:
    """positionIdx для LONG-входа по ответу position/list (уже запрошенному).

    hedge-режим определяется по НАЛИЧИЮ записи positionIdx 1/2 в ответе — они есть
    даже при size=0. Символ без позиции в hedge-режиме иначе получает idx=0 и
    Bybit отвечает 10001 «position idx not match position mode» (LINK/ARB/ENA/…).
    """
    if not (pos_data and pos_data.get('retCode') == 0):
        return position_idx(sym, 'Buy')
    plist = pos_data['result'].get('list', [])
    if {int(p.get('positionIdx', 0)) for p in plist} & {1, 2}:
        learn_position_idx(sym, 1)
        return 1  # LONG (Buy) в hedge-режиме = positionIdx 1
    for p in plist:
        if float(p.get('size', 0)) > 0:
            return int(p.get('positionIdx', 0))
    return position_idx(sym, 'Buy')


def format_regime_tag(regime_name: str) -> str:
    """`TRENDING_DOWN` → ` | рынок: 📉 Trending Down`. Пусто для NEUTRAL/None.

    Это ГЛОБАЛЬНЫЙ режим рынка (LSTM по BTC/ETH, `lstm_regime.predict_regime`),
    а не характеристика монеты входа: LONG в TRENDING_DOWN разрешён с 20.10
    (стратегия покупает перепроданный дип у нижней ленты Боллинджера).
    """
    if not regime_name or regime_name == 'NEUTRAL':
        return ''
    from .regime import REGIME_EMOJI, REGIME_LABELS
    return (f' | рынок: {REGIME_EMOJI.get(regime_name, "📊")} '
            f'{REGIME_LABELS.get(regime_name, regime_name)}')


# ── Pre-trade gate (детерминированные правила ПОСЛЕ стратегии) ──
_LOCK_TMPL = os.path.join(DATA_DIR, 'locks', '{sym}.lock')
_GATE_DAY_PNL_FILE = os.path.join(DATA_DIR, 'gate_day_pnl.json')


def _gate_lock_path(sym: str) -> str:
    """Путь lock-файла символа (окружение не нужно — нужен сам файл)."""
    return _LOCK_TMPL.format(sym=sym)


def _gate_instrument_limits(sym: str) -> tuple[float, float]:
    """(minOrderAmt, minOrderQty) символа из instruments-info с кешем на процесс.

    Отдельно от `_get_qty_limits` (auto_tp), потому что гейту нужен ещё и
    минимальный НОТИОНАЛ: лот 1 ед. по $0.001 и по $700 — разные сделки.
    Кешируется только успешный ответ: одна сетевая ошибка не должна до
    рестарта процесса отключать правило минимального лота.
    """
    cache = _gate_instrument_limits.__dict__.setdefault('_cache', {})
    if sym in cache:
        return cache[sym]
    amt = qty = 0.0
    try:
        data = bybit('GET', f'/v5/market/instruments-info?category=linear&symbol={sym}')
        if data and data.get('retCode') == 0:
            instruments = data['result'].get('list', [])
            if instruments:
                lf = instruments[0].get('lotSizeFilter', {})
                amt = float(lf.get('minOrderAmt') or 0)
                qty = float(lf.get('minOrderQty') or 0)
                if amt > 0 or qty > 0:
                    cache[sym] = (amt, qty)     # кеш только по факту данных
                    return cache[sym]
                log_event(f'⚠️ GATE {sym}: instruments-info без minOrderAmt/minOrderQty')
                return (0.0, 0.0)
    except Exception as e:
        log_event(f'⚠️ GATE {sym}: instruments-info недоступен: {e}')
    return (0.0, 0.0)      # не кешируем: следующий вход попробует снова


def _gate_day_pnl_pct() -> float | None:
    """Дневной PnL в % капитала: risk_manager (SSOT) → файл → None.

    None означает «источника нет» — гейт закрывает вход (fail-closed). Ноль
    вместо None маскировал бы отключённый дневной лимит: «PnL ровно 0%» и
    «PnL неизвестен» — разные состояния, а последствие у них одно — вход.
    """
    try:
        from .position_sizing import get_deposit
        from .risk_manager import get_daily_pnl
        total = float((get_daily_pnl() or {}).get('total_pnl') or 0.0)
        deposit = float(get_deposit() or 0.0)
        if deposit > 0:
            return total / deposit * 100.0
        log_event('⚠️ GATE: депозит 0 — day_pnl_pct не посчитан')
    except Exception as e:
        log_event(f'⚠️ GATE: risk_manager day PnL недоступен ({type(e).__name__}: {e})')
    try:
        with open(_GATE_DAY_PNL_FILE, encoding='utf-8') as f:
            return float(json.load(f)['day_pnl_pct'])
    except FileNotFoundError:
        return None          # внешний контур не публикует PnL → вход не проверен
    except Exception as e:
        log_event(f'⚠️ GATE: day_pnl_pct не прочитан ({type(e).__name__}: {e})')
        return None


def _entry_stop_distance(entry: float, atr: float, leverage: float) -> float:
    """Доля от входа, на которой РЕАЛЬНО встаёт стоп (конвенция unified_sl).

    `unified_sl._calc_default_sl`: dist = clamp(1.5×ATR/entry, 3%, 10%), сверху
    ещё кламп по ликвидации 0.8/lev. Стоп всегда НИЖЕ входа — это и есть причина,
    по которой гейт не имеет права считать стоп от `bb.lower × 0.93`: при входе
    ниже полосы такой «стоп» оказывается выше входа (NEAR 20.12: entry 1.79,
    «стоп» 1.845) и уровни LONG нарушаются на здоровом плане.
    """
    try:
        from .unified_sl import LIQ_SAFETY as _liq_safety
        from .unified_sl import _sl_params
        mult, lo, hi = _sl_params()
    except Exception:                     # unified_sl недоступен — дефолты того же контракта
        mult, lo, hi, _liq_safety = 1.5, 0.03, 0.10, 0.8
    lev = float(leverage or 0)
    if lev > 0:
        hi = min(hi, _liq_safety / lev)
        lo = min(lo, hi)
    if atr and atr > 0 and entry > 0:
        return max(lo, min(hi, mult * atr / entry))
    return hi


def _gate_stop_price(price: float, atr: float, leverage: float) -> float:
    """Цена стопа для плана гейта — по конвенции unified_sl, а не BB×0.93."""
    entry = float(price or 0)
    if entry <= 0:
        return 0.0
    dist = _entry_stop_distance(entry, float(atr or 0), leverage)
    return round(entry * (1 - dist), 8)


def _gate_market_context(sym: str, tf_seconds: float = 86400.0) -> dict:
    """Рыночный контекст для гейта одним запросом kline.

    Возвращает {'last_close': float, 'data_age_s': float, 'adv_usd': float}:
    закрытие и оборот последнего ЗАКРЫТОГО бара + возраст его конца.
    Возраст считается от `start + tf`, иначе незакрытая свеча даёт age < tf
    и правило свежести не срабатывает никогда (порог max(300, 2*tf)).
    Сетевой вызов здесь — до flock, чтобы не держать лок символа на сети.
    """
    try:
        data = bybit('GET', f'/v5/market/kline?category=linear&symbol={sym}'
                            f'&interval=D&limit=25')
        bars = (data or {}).get('result', {}).get('list', []) or []
        now_ms = time.time() * 1000.0
        tf_ms = tf_seconds * 1000.0
        closed = []
        for bar in bars:
            try:
                start_ms = float(bar[0])
                close = float(bar[4])
            except (TypeError, ValueError, IndexError):
                continue
            if start_ms + tf_ms <= now_ms:          # бар уже закрыт
                closed.append({'start_ms': start_ms, 'close': close,
                               'turnover': float(bar[6]) if len(bar) > 6 else 0.0})
        if not closed:
            raise ValueError('в kline нет закрытых баров')
        closed.sort(key=lambda b: b['start_ms'])
        last = closed[-1]
        turnovers = [b['turnover'] for b in closed[-20:] if b['turnover'] > 0]
        return {
            'last_close': last['close'],
            'data_age_s': max(0.0, (now_ms - (last['start_ms'] + tf_ms)) / 1000.0),
            'adv_usd': (sum(turnovers) / len(turnovers)) if turnovers else 0.0,
        }
    except Exception as e:
        log_event(f'⚠️ GATE {sym}: рыночный контекст не получен ({type(e).__name__}: {e})')
    # fail-closed: без kline возраст неизвестен → данные считаются протухшими
    return {'last_close': 0.0, 'data_age_s': float('inf'), 'adv_usd': 0.0}


def _gate_check_for_long(sym: str, price: float, bb2: dict, ctx: dict | None = None):
    """Собрать план и прогнать его через `bybit_ws.gate.check`.

    Возвращает (result, plan). Исключения НЕ ловятся здесь — обёртка на месте
    вызова обязана превратить их в пропуск входа (fail-closed).
    """
    from .gate import check as gate_check
    from .journal import calibration as _cal
    from .position_sizing import get_atr, get_deposit

    atr = get_atr(sym, 'D')
    if atr is None:
        raise ValueError(f'ATR недоступен для {sym} — fail-closed')
    min_amt, min_qty = _gate_instrument_limits(sym)
    try:
        resolved = _cal.resolved_calls_count()
    except Exception:
        resolved = 0
    ctx = ctx or _gate_market_context(sym)
    # Стоп — по конвенции unified_sl (ATR-based, ниже входа), а не BB×0.93:
    # та формула даёт стоп ВЫШЕ входа, когда вход стоит ниже нижней полосы.
    stop = _gate_stop_price(price, atr, _strategy_leverage('Buy'))
    plan = {
        'capital': get_deposit(),
        'side': 'long',
        'entry': price,
        'stop': stop,
        'target': bb2.get('middle', 0) or 0,
        'atr': atr,
        'last_close': ctx.get('last_close') or price,   # нет закрытия — не выдумываем погоню
        'data_age_s': ctx.get('data_age_s', float('inf')),
        'adv_usd': ctx.get('adv_usd', 0.0),
        'tf_seconds': 86400,
        'instrument': 'perp',
        # Вход ставится лимиткой (PostOnly) — гейт обязан знать это, чтобы не
        # трактовать «вход ниже рынка» как погоню за ценой.
        'order_type': 'limit',
        'min_order_amt': min_amt,
        'min_order_qty': min_qty,
        'p_win': 0.5,
        'resolved_calls': resolved,
        'day_pnl_pct': _gate_day_pnl_pct(),
    }
    # Фандинг — обязательное правило гейта (31.12.2026): ставка и интервал из
    # bulk-кеша тикеров (тот же запрос, что скоринг), плечо — стратегии.
    _f_rate, _f_iv = _funding_info(sym)
    plan['funding_rate'] = _f_rate if _f_rate is not None else float('nan')
    if _f_iv:
        plan['funding_interval_h'] = _f_iv
    plan['leverage'] = _strategy_leverage('Buy')
    return gate_check(plan), plan


def _entry_discount(sym_discount, regime_discount) -> float:
    """Дисконт входа от нижней BB: МИНИМУМ, а не произведение.

    `entry_discount` из per_symbol_optimal.json оптимизирован на исторических
    свечах без режимного множителя (`optimize_params.backtest_params` берёт
    только `entry_discount`), поэтому произведение 0.95 × 0.90 = 0.855 уводило
    лимитку на 20–26% ниже рынка и ниже любого стопа — у всех 22 символов
    конфига. Режим может ужесточить вход, но не складываться с per-symbol.
    """
    try:
        sym_d = float(sym_discount or 1.0)
    except (TypeError, ValueError):
        sym_d = 1.0
    try:
        reg_d = float(regime_discount or 1.0)
    except (TypeError, ValueError):
        reg_d = 1.0
    if sym_d <= 0:
        sym_d = 1.0
    if reg_d <= 0:
        reg_d = 1.0
    return min(sym_d, reg_d)


def _entry_level_price(bb2: dict, discount: float, cur: float,
                       atr: float, slip: float | str | None = None) -> tuple:
    """Цена лимитки входа: lower × discount с потолком от текущего рынка.

    Лимитка, ушедшая глубоко под цену, за TTL (2ч) не исполнится: символ занят,
    вход не открыт, cleanup снимает ордер и цикл ставит ту же цену — пруф
    20.12.2026: NEAR −23% от рынка, 3 авто-снятия за сутки, 0 исполнений за 7 дней.
    Потолок — тот же конверт, что у правила погони гейта (3% / 1 ATR), иначе
    вход отсекается на ровном месте на низковолатильных символах.

    Дефолт потолок — 1 % от рынка (решение владельца 28.12.2026: лимитки на −3 %
    за 7 суток дали 6 наливов из 163 постановок, `filled=6/placed=163`,
    `scripts/fill_funnel_report.py --hours 168`; близкий вход наливается чаще).
    Переопределяется `BYBIT_ENTRY_MAX_SLIP` (доля, напр. 0.01).

    Returns:
        (price, capped) — capped=True, если уровень подвинут к рынку.
    """
    level = float(bb2['lower']) * discount
    cur = float(cur or 0)
    if cur <= 0:
        return round(level, 4), False
    if slip is None:
        slip = os.getenv('BYBIT_ENTRY_MAX_SLIP', '0.01')
    try:
        slip = float(slip)
    except (TypeError, ValueError):
        slip = _ENTRY_MAX_SLIP_DEFAULT
    if slip <= 0:
        slip = _ENTRY_MAX_SLIP_DEFAULT
    max_gap = cur * slip
    try:
        atr = float(atr or 0)
    except (TypeError, ValueError):
        atr = 0.0
    if atr > 0:
        max_gap = min(max_gap, atr)
    if level < cur - max_gap:
        return round(cur - max_gap, 4), True
    return round(level, 4), False


def post_only_safe_price(price: float, bid: float) -> float:
    """PostOnly-лимитка на покупку не может стоять выше лучшего бида.

    `_entry_level_price` двигает уровень только ВНИЗ (когда он глубоко под
    рынком). Обратный случай — цена ушла ниже нижней BB (bb_pos < 0): уровень
    `lower × discount` оказывается ВЫШЕ рынка, и PostOnly-ордер биржа отбивает
    мгновенно (ONDOUSDT 22.12.2026 00:01:04: лимит $0.1505 при рынке $0.146,
    rejectReason=EC_PostOnlyWillTakeLiquidity). Клампим к биду.
    """
    if bid > 0 and price >= bid:
        return round(bid, 4 if bid >= 1 else 6)
    return price


_TICKER_CACHE: dict = {'ts': 0.0, 'map': {}}
_TICKER_TTL = 15.0


def _live_bid(sym: str) -> float:
    """Живой рынок: bid1Price (фолбэк lastPrice), bulk-снимок раз в 15с.

    bb2['cur'] — закрытие дневной свечи на момент запроса: на быстром сливе
    он отстаёт от рынка, и лимитка встаёт выше него. Возвращает 0.0, если
    тикер не получен (тогда caller падает на bb2['cur']).
    """
    global _TICKER_CACHE
    now = time.time()
    if not _TICKER_CACHE['map'] or now - _TICKER_CACHE['ts'] > _TICKER_TTL:
        r = bybit('GET', '/v5/market/tickers?category=linear')
        if isinstance(r, dict) and r.get('retCode') == 0:
            _TICKER_CACHE = {'ts': now,
                             'map': {t.get('symbol'): t
                                     for t in (r.get('result') or {}).get('list') or []}}
    t = _TICKER_CACHE['map'].get(sym) or {}
    for field in ('bid1Price', 'lastPrice'):
        try:
            v = float(t.get(field) or 0)
        except (TypeError, ValueError):
            v = 0.0
        if v > 0:
            return v
    return 0.0


def _sizing_skip_message(sym: str, raw_score: float, normalized_score: float) -> str:
    """Сообщение о пропуске входа из-за нулевой маржи (никогда не пустое).

    `_score_multiplier` возвращает 0 при score < 5.5 (raw < 27.5 из 55), и код
    молча делал `continue`: кандидат, прошедший min_score режима, порог
    bb_threshold и MTF-конфлюенс, исчезал из лога без следа (ONDO 20.12:
    score 24/55 → 0 строк, «почему не вошли» не восстановить). Разные причины
    получают разные метки, чтобы фильтр искался по логу, а не по коду.
    """
    if normalized_score < 5.5:
        return (f'🎯 SCORE FLOOR {sym}: score={raw_score:.0f}/55 '
                f'(< 5.5 норм. порога сайзинга) — маржа 0, вход пропущен')
    return (f'💤 SIZING ZERO {sym}: margin=0 '
            f'(score={raw_score:.0f}/55, замок/депозит) — вход пропущен')


def _num_str(v) -> str:
    """Компактная запись числа для лога: 0.001 → '0.001', 1e-05 → '0.00001'.

    `str(1e-05)` в логе нечитаем, а `{:.4f}` превращает 0.0005 в 0.0005 — но
    ломает шаг 0.00001 в '0.0000'. Decimal сохраняет и то, и другое. None/пусто
    → 'n/a': вызывающая сторона может не знать лимиты символа.
    """
    if v is None:
        return 'n/a'
    return format(Decimal(str(v)).normalize(), 'f')


def _streak_skip_message(sym: str, qty, min_qty, margin: float, lev,
                         mult: float, price: float, step) -> str:
    """Причина пропуска входа в ветке STREAK SIZE — с числами (29.12.2026).

    Лог 29.12: `⚠️ STREAK SIZE BTCUSDT: урезанный размер << minOrderQty — вход
    пропущен`. По строке нельзя было отличить «резал множитель серии» от
    «базовый размер не дотягивает до пола» и восстановить маржу/плечо/цену/шаг.
    Префикс `STREAK SIZE {sym}:` оставлен как был — греп по логу не меняется.
    """
    return (f'⚠️ STREAK SIZE {sym}: size ×{_num_str(mult)} → qty={_num_str(qty)} '
            f'< minOrderQty={_num_str(min_qty)} (margin=${margin:.2f}, '
            f'leverage={_num_str(lev)}x, price=${price:.4f}, '
            f'step={_num_str(step)}) — вход пропущен')


def _sizing_floor_message(sym: str, margin: float, lev, price: float) -> str:
    """Пропуск ДО streak: базовый размер (без множителя) ниже minOrderQty.

    Отдельная метка `SIZING FLOOR`, чтобы не валить причину на серию убытков:
    при mult=1.0 размер всё равно не проходит пол, значит дело не в streak.
    """
    notional = margin * float(lev or 0)
    return (f'⚠️ SIZING FLOOR {sym}: margin=${margin:.2f} × '
            f'leverage={_num_str(lev)}x = notional ${notional:.2f} при '
            f'price=${price:.4f} — базовый размер < minOrderQty, вход пропущен '
            f'(streak не при чём)')


def _ensemble_gate(sym: str, s: dict, bb2: dict, regime_name: str,
                   regime_conf: float) -> tuple[str | None, bool]:
    """Фаза 5.6: ансамбль RF+LSTM+RL — (decision|None, skip)."""
    ensemble_decision = None
    if ML_ENABLED:
        try:
            from .ensemble import ensemble_should_enter as _ensemble_check
            market_state = {
                'regime': regime_name, 'regime_conf': regime_conf,
                'mtf_confluence': s.get('mtf', {}).get('confluence', 2) if 'mtf' in s else 2,
                'days_since_entry': 0, 'daily_return': 0.0,
            }
            signal_data = {
                'score': s.get('score', 25), 'bb_pos': s.get('bb_pos', 50),
                'bb_width': s.get('bb_width', 10), 'price': s.get('cur', 0),
                'lower_bb': bb2.get('lower', 0), 'upper_bb': bb2.get('upper', 0),
                'middle_bb': bb2.get('middle', 0),
                'entry': s.get('cur', 0), 'timeframe': 'D', 'mode': 'long',
                'funding': s.get('funding', 0.0),
            }
            ens_enter, ens_conf, ens_details = _ensemble_check(signal_data, market_state)
            if not ens_enter:
                ws = ens_details['weighted_score']
                th = ens_details['threshold']
                log_event(f'🤖 Ensemble skip {sym}: score={ws:.2f}<{th}')
                return None, True
            ensemble_decision = f'Ensemble({ens_conf:.0%})'
        except Exception as e:
            log_event(f'⚠️ Ensemble error for {sym} — fallback to heuristic: {e}')
    return ensemble_decision, False


def _ob_gate(sym: str, s: dict, regime_name: str) -> bool:
    """Orderbook imbalance filter (27.06): False — вход блокируется."""
    try:
        from .orderbook_filter import (
            get_orderbook_imbalance,
            should_enter_by_imbalance,
        )
        ob_ok, ob_reason = should_enter_by_imbalance(sym, 'Buy', regime_name)
        if not ob_ok:
            log_event(f'📊 OB BLOCK {sym}: {ob_reason}')
            # Контрфакт: фильтр требует перевеса покупателей, а на падающем
            # рынке стакан 0.48-0.50 режет ВСЕ лонги. Без этих записей не
            # ответить, спасает фильтр или душит — данные копятся в
            # counterfactual_entries, порог не трогаем до цифр.
            try:
                from .state_db import db as _sdb
                _sdb.log_counterfactual(sym, 'Buy', s['score'], s['bb_pos'],
                                        s['cur'], get_orderbook_imbalance(sym),
                                        f'ob:{ob_reason}')
            except Exception as e:
                log_event(f'⚠️ auto_entry: counterfactual entry log: {type(e).__name__}: {e}')
            return False
    except Exception as e:
        log_event(f'⚠️ auto_entry: orderbook imbalance filter: {type(e).__name__}: {e}')
    return True


def _volume_gate(sym: str) -> bool:
    """Volume confirmation filter (28.06): False — вход блокируется."""
    try:
        from .volume_filter import volume_ok
        vol_ok, vol_reason = volume_ok(sym)
        if not vol_ok:
            log_event(f'📊 VOL BLOCK {sym}: {vol_reason}')
            return False
    except Exception as e:
        log_event(f'⚠️ auto_entry: volume filter: {type(e).__name__}: {e}')
    return True


def _judge_gate(sym: str, s: dict, price: float, bb2: dict, regime_name: str) -> bool:
    """Фаза 6.8: cross-model entry judge (Nemotron): True — вход разрешён."""
    try:
        from .entry_judge import should_enter as judge_should_enter
        # Ориентир SL для судьи: auto_sl ставит LONG-SL от mark*0.95, а не
        # от BB lower. Лимитка стоит на 10-12% ниже BB lower (дисконт входа),
        # поэтому прежний _est_sl = lower*0.95 оказывался ВЫШЕ цены входа —
        # судья справедливо блокировал 100% лонгов «SL не с той стороны».
        _est_sl = round(price * 0.95, 8)
        can_enter, judge_reason = judge_should_enter(
            symbol=sym, side='Buy', score=s['score'],
            bb_pos=s['bb_pos'], entry_price=price,
            cur_price=s.get('cur', price),
            sl_price=_est_sl,
            funding_rate=s.get('funding', 0.0),
            bb_lower=bb2.get('lower', 0), bb_upper=bb2.get('upper', 0),
            mtf_confluence=s.get('mtf', {}).get('confluence', 0) if 'mtf' in s else 0,
            regime=regime_name,
        )
        if not can_enter:
            log_event(f'🧑‍⚖️ ENTRY JUDGE BLOCK {sym}: {judge_reason}')
            return False
    except Exception as e:
        log_event(f'⚠️ entry_judge {sym}: {e}')
        return False  # fail-closed: при ошибке судьи — не входим
    return True


def _corr_gate(sym: str, positions: dict) -> float:
    """Correlation-adjusted sizing (27.06): множитель 0.5/1.0 или -1 при блоке."""
    corr_sizer = 1.0
    if positions:
        try:
            from .correlation import max_corr_with_open
            max_c, corr_sym = max_corr_with_open(sym, positions)
            if max_c > 0.85:
                log_event(f'🔗 CORR BLOCK {sym}: r={max_c:+.2f} с {corr_sym} > 0.85 (концентрация)')
                return -1
            elif max_c > 0.70:
                corr_sizer = 0.5
                log_event(f'🔗 CORR {sym}: r={max_c:+.2f} с {corr_sym} → size ×0.5')
            elif max_c < -0.70:
                log_event(f'🔗 HEDGE {sym}: r={max_c:+.2f} с {corr_sym} (отрицательная — диверсификация)')
        except Exception as e:
            # fail-closed: без корреляционной проверки не входим
            log_event(f'⚠️ CORR CHECK FAILED {sym}: {e} — вход заблокирован')
            return -1
    return corr_sizer


def _chase_gate(sym: str) -> bool:
    """Anti-chasing: False — монета уже разогналась >CHASE_PCT%."""
    try:
        from bybit_ws.chase_guard import is_chasing
        _k = bybit('GET', f'/v5/market/kline?category=linear&symbol={sym}&interval=D&limit={CHASE_LOOKBACK + 3}')
        if _k and _k.get('retCode') == 0:
            _closes = [float(c[4]) for c in reversed(_k['result'].get('list', []))]
            if is_chasing(_closes, CHASE_PCT, CHASE_LOOKBACK):
                log_event(f'⛔ CHASE BLOCK {sym}: рост >{CHASE_PCT}% за {CHASE_LOOKBACK} свечей')
                return False
    except Exception as e:
        log_event(f'⚠️ chase guard failed for {sym}: {e} — вход заблокирован')
        return False
    return True


def _daily_limit_gate(sym: str) -> bool:
    """Anti-overtrading: False — дневной лимит LONG-входов исчерпан."""
    try:
        from bybit_ws.trade_limits import allow_by_daily_count
        _today = _count_today_entries()
        _ok, _reason = allow_by_daily_count(_today, MAX_DAILY_TRADES)
        if not _ok:
            log_event(f'⛔ DAILY LIMIT {sym}: {_reason} ({_today}/{MAX_DAILY_TRADES})')
            return False
    except Exception as e:
        log_event(f'⚠️ daily-limit check failed for {sym}: {e} — вход заблокирован')
        return False
    return True


def _streak_gate() -> bool:
    """v4: streak check — False, если входы заблокированы серией лосей."""
    try:
        from bybit_ws.journal.self_learn import get_streak_status
        streak = get_streak_status()
        if streak.get("blocked"):
            log_event(f'🛑 STREAK BLOCK: {streak["consecutive_losses"]} losses — входы заблокированы на {streak["remaining_hours"]:.1f}ч')
            return False
    except Exception as e:
        log_event(f'⚠️ auto_entry: streak block check: {type(e).__name__}: {e}')
    return True


def _cooldown_gate(sym: str) -> bool:
    """Кулдаун после SL по символу: False — вход ещё заблокирован."""
    cooldown = _load_cooldown()
    cfg = Config()
    cooldown_sl = cfg.strategy.long.get('cooldown_after_sl', 14400)
    if sym in cooldown:
        elapsed = time.time() - cooldown[sym]
        if elapsed < cooldown_sl:
            return False
    return True


def _blacklist_gate(sym: str) -> bool:
    """Перманентный blacklist: False — символ в списке «не входить вообще»."""
    from .symbol_blacklist import is_blacklisted as _is_blacklisted
    if _is_blacklisted(sym):
        log_event(f'🚫 auto_entry: {sym} в blacklist — пропускаю')
        return False
    return True


def _open_limit_gate(sym: str) -> bool:
    """Уже висит лимитка на вход по символу — вторую не ставим (False)."""
    # Прецедент 12.11: XRPUSDT получил два ордера (0.9069 и 0.9078) в
    # разных циклах, позиции-то ещё нет, и «позиция уже есть» не сработало —
    # лимитки удваивали экспозицию по символу.
    if sym in _open_entry_symbols():
        log_event(f'⏭️ auto_entry: {sym} — уже висит лимитка на вход, пропускаю')
        return False
    return True


def _volatility_gate(sym: str) -> bool:
    """Volatility filter: False на high-vol символе (fail-open при ошибке)."""
    from .volatility_filter import is_high_volatility
    blocked, _ratio, reason = is_high_volatility(sym)
    if blocked:
        log_event(f'🚫 VOL-FILTER {sym}: {reason}')
        return False
    return True


def _duplicate_position_gate(sym: str) -> bool:
    """Повторная проверка позиции перед ордером: False — позиция уже есть."""
    recheck = bybit('GET', f'/v5/position/list?category=linear&settleCoin=USDT&symbol={sym}')
    if recheck and recheck.get('retCode') == 0:
        for rp in recheck['result'].get('list', []):
            if float(rp.get('size', 0)) > 0:
                log_event(f'⏭️ Дубль {sym}: позиция уже есть — пропускаем')
                return False
    return True


def _funds_gate(sym: str, margin: float) -> bool:
    """Проверка свободных средств перед ордером: False — мало денег (кулдаун)."""
    try:
        w = account_wallet()
        available_usdt = w['available'] if w else 0.0
        required = margin * 1.05  # +5% запас на комиссию
        if available_usdt < required:
            _cd_h = Config().strategy.long.get('cooldown_after_sl', 14400) / 3600
            log_event(f'💰 LOW FUNDS {sym}: need ${required:.1f}, have ${available_usdt:.1f} — кулдаун {_cd_h:.0f}ч')
            record_sl_hit(sym)  # кулдаун через cooldown.json
            return False
    except Exception as e:
        log_event(f'⚠️ balance check failed for {sym}: {e}')  # API может отвалиться — лучше войти без проверки чем пропустить сигнал
    return True


def _score_candidates(candidates: list, min_score: float,
                      optuna_min_scores: dict, regime_name: str) -> list:
    """Скоринг кандидатов скана: [(sym, ticker_line)] → scored."""
    scored = []
    for sym, ticker_line in candidates:
        bb = _get_bb_ws(sym, 'D')
        if not bb:
            continue
        result = full_score_coin(sym, bb, ticker_line)
        # v4: Per-symbol min_score: canary → symbol_profile → session → optuna → global
        sym_min_score = optuna_min_scores.get(sym, min_score)
        try:
            from bybit_ws.journal.self_learn import (
                get_canary_param,
                get_session_modifier,
                get_symbol_params,
                pick_bandit_params,
            )
            sym_min_score = get_canary_param('min_score', sym_min_score, symbol=sym, side='buy')
            # Bandit: Thompson-сэмпл руки на этот скан. Выбранную руку запоминаем —
            # при входе она уйдёт в record_arm_assignment, иначе кредит уедет не туда.
            _bp, _arm_idx = pick_bandit_params(regime_name)
            if _bp and 'min_score' in _bp:
                sym_min_score = _bp['min_score']
                _SCAN_ARMS[(sym, 'buy')] = (regime_name, _arm_idx)
            # Per-symbol profile override (специфичнее bandit)
            sym_min_score = get_symbol_params(sym, 'min_score', sym_min_score)
            # Session modifier
            sym_min_score = int(sym_min_score * get_session_modifier('min_score'))
        except Exception as e:
            log_event(f'⚠️ auto_entry: per-symbol min_score (bandit/profile/session): {type(e).__name__}: {e}')
        if result and result['score'] >= sym_min_score:
            scored.append(result)
    return scored


def _record_ab_entry(sym: str, s: dict, price: float, qty) -> None:
    """Фаза 5.3: A/B-тест стратегий — запись paper-входа (телеметрия)."""
    try:
        from .ab_test import (
            _generate_signal_id,
            assign_variant,
            is_ab_enabled,
            record_paper_entry,
        )
        if is_ab_enabled():
            # id и группа — из full_score_coin: assign_variant() кидал
            # случайный вариант, не тот, что применил ML-гейт
            signal_id = s.get('signal_id') or _generate_signal_id(sym, 'Buy')
            variant = s.get('ab_group') or assign_variant(sym, 'Buy', s['score'])
            record_paper_entry(signal_id, variant, sym, 'Buy', 'long',
                              price, qty, s['score'])
            log_event(f'🧪 A/B: {sym} → вариант {variant} (score={s["score"]})')
    except Exception as e:
        log_event(f'⚠️ ab_test {sym}: {e}')


def _ticker_lines_for(universe: list) -> dict:
    """Строки тикера по всем символам универсума: CLI, затем REST-добор.

    `bybit tickers` печатает только **топ-50 по обороту** (`bybit-fmt`
    обрезает список), а универсум шире: из 46 символов строку получали 17,
    остальные 29 выпадали ДО скоринга без единой строки в логе (20.12.2026:
    `scan timings (17 симв)` при 46 в универсуме). Символ без строки = -inf
    к шансу входа, хотя по данным он живой и ликвидный (AVAX, INJ, APT, ATOM…).

    Добор идёт одним bulk-запросом `/v5/market/tickers?category=linear`
    (отдаёт все символы биржи), формат строки — тот же, что печатает CLI,
    поэтому `_parse_ticker_line` разбирает её без изменений.

    Returns:
        {symbol: ' строка тикера '} — только для символов из `universe`.
    """
    lines = {}
    try:
        r = safe_run([BYBIT_CLI, 'tickers'], timeout=15)
        if r.returncode == 0:
            for line in r.stdout.split('\n'):
                for sym in universe:
                    if sym in line:
                        lines.setdefault(sym, line)
                        break
    except Exception as e:
        log_event(f'⚠️ auto_entry tickers: {e}')

    missing = [s for s in universe if s not in lines]
    if not missing:
        return lines

    try:
        from .api import bybit
        resp = bybit('GET', '/v5/market/tickers?category=linear')
        if not resp or resp.get('retCode') != 0:
            log_event(f'⚠️ tickers REST-добор: {resp.get("retMsg") if resp else "нет ответа"} '
                      f'— без строки {len(missing)} символов')
            return lines
        by_sym = {t['symbol']: t for t in resp['result'].get('list', [])}
        filled = 0
        for sym in missing:
            t = by_sym.get(sym)
            if not t:
                continue
            # Формат 1-в-1 как у `bybit tickers`: ранг, символ, цена, объём, оборот.
            lines[sym] = (f'  1 {sym} ${float(t["lastPrice"]):<14.6f} '
                          f'{float(t.get("volume24h", 0)):>12,.0f} '
                          f'${float(t.get("turnover24h", 0)):>14,.0f}')
            filled += 1
        if filled:
            log_event(f'📊 tickers: CLI дал {len(universe) - len(missing)}, '
                      f'REST добрал {filled} из {len(missing)}')
        still = [s for s in missing if s not in lines]
        if still:
            log_event(f'⛔ tickers: нет данных по {len(still)} симв: {", ".join(still[:10])}'
                      f'{"…" if len(still) > 10 else ""} — они не сканируются')
    except Exception as e:
        log_event(f'⚠️ tickers REST-добор упал: {type(e).__name__}: {e} '
                  f'— без строки {len(missing)} символов')
    return lines


def auto_entry_scan(positions):
    """Скрининг и авто-вход по 9-метричному скорингу (v4.0 + LSTM-режим 5.4)."""
    entries = []

    # ── Сверка прошлых лимиток: вход пишется только по факту исполнения ──
    try:
        for _msg in settle_pending_entries():
            log_event(_msg)
    except Exception as e:
        log_event(f'⚠️ settle_pending_entries: {type(e).__name__}: {e}')

    # ── Фаза 5.4: проверка режимного флага LONG ──
    from . import REGIME_LONG_ENABLED
    if not REGIME_LONG_ENABLED:
        log_event('🚫 REGIME_AUTO: LONG отключён по режиму рынка')
        return entries

    active = set(positions.keys())

    # ── Фаза 5.4: адаптивные параметры от режима ──
    regime_params, regime_name, regime_conf = _get_regime_params()
    min_score = regime_params['min_score']
    entry_discount_mult = regime_params['entry_discount']
    aggression = regime_params['aggression']

    # ── Фаза 5.2: Optuna per-symbol min_score (приоритет над режимом) ──
    _optuna_min_scores = {}
    if os.environ.get('BYBIT_OPTUNA_ENABLED', '0') == '1':
        try:
            from .optuna_tuner import load_optuna_params
            optuna_p = load_optuna_params()
            for sym, params in optuna_p.items():
                if 'min_score' in params:
                    _optuna_min_scores[sym] = params['min_score']
        except Exception as e:
            log_event(f'⚠️ auto_entry: optuna min_score load: {type(e).__name__}: {e}')
    all_watch = scan_universe()

    # Строки тикера по ВСЕМУ универсуму (CLI топ-50 + REST-добор, см. _ticker_lines_for).
    _tlines = _ticker_lines_for(all_watch)

    candidates = []
    for sym in all_watch:
        if sym in active:
            continue
        line = _tlines.get(sym)
        if line:
            candidates.append((sym, line))

    _t0 = time.time()
    scored = _score_candidates(candidates, min_score, _optuna_min_scores, regime_name)

    # ── Фаза 4.3.1: Multi-TF конфлюенс-фильтр ──
    _t1 = time.time()
    scored = _filter_by_mtf_confluence(scored, 'LONG')
    log_event(f'⏱ scan timings: score={_t1 - _t0:.1f}s confluence={time.time() - _t1:.1f}s'
              f' ({len(candidates)} симв)')

    scored.sort(key=lambda x: x['score'], reverse=True)

    # ── Режим-гейт (06.12.2026): в TRENDING_DOWN не входим в LONG.
    # Бэктест regime-routing (4H, engine.simulate): лонги в медвежьем окне
    # WR 20% / -94%, шорты WR 60-75% / +86%. Живой auto_entry — long-only,
    # поэтому здесь жёсткий блок лонгов в нисходящем режиме (ловля ножей).
    # Fail-open: режим не опознан → гейт не мешает. Лог — один раз на скан.
    _block_longs = regime_name == 'TRENDING_DOWN'
    if _block_longs and scored:
        log_event(f'🌧 REGIME DOWN: LONG-входы заблокированы для {len(scored)} '
                  f'кандидатов (falling knife)')

    for s in scored:
        try:
            sym = s['symbol']
            if _block_longs:
                continue

            # ── v4: Streak check — блокируем вход при серии лосей ──
            if not _streak_gate():
                continue

            if not _cooldown_gate(sym):
                continue

            # Перманентный blacklist: символы, в которые НЕ входить вообще
            if not _blacklist_gate(sym):
                continue

            # Уже висит лимитка на вход по этому символу — вторую не ставим.
            if not _open_limit_gate(sym):
                continue

            # Маржа от score с учётом агрессии режима (Фаза 5.4)
            # Volatility filter: block high-vol symbols, scale margin (fail-open)
            if not _volatility_gate(sym):
                continue
            from .volatility_filter import volatility_scale
            normalized_score = min(10, s['score'] / 5)  # 25→5, 50→10
            margin = margin_for_strategy('long', score=normalized_score, symbol=sym) * aggression * volatility_scale(sym)
            if margin <= 0:
                # Причина пропуска обязана попасть в лог (см. _sizing_skip_message).
                log_event(_sizing_skip_message(sym, s['score'], normalized_score))
                continue

            # ── Фаза 4.3.6: MTF-конфлюенс → бонус к позиции ──
            confluence_mult = 1.0
            if 'mtf' in s:
                mtf_conf = s['mtf'].get('confluence', 0)
                if mtf_conf == 3:
                    confluence_mult = 1.5   # +50% при 3/3
                elif mtf_conf == 2:
                    confluence_mult = 1.15  # +15% при 2/3
            margin *= confluence_mult

            # ── Клампим маржу в бюджет концентрации ДО расчёта qty ──
            # Иначе бонус за конфлюенс (×1.5) превращает легальный минимальный
            # лот в «сверх 5% от equity» и вход режется целиком (лог CONC BLOCK
            # 18.12: $7.5 / $85 при min_margin $5 → 0 сделок).
            try:
                from .position_sizing import _FB_MIN_MARGIN, get_deposit
                from .position_sizing import _p as _ps_p
                from .risk_manager import (
                    MAX_RISK_PER_SYMBOL_PCT,
                    cap_margin_by_concentration,
                )
                _mm = float(_ps_p('min_margin', _FB_MIN_MARGIN))
                _equity = float(get_deposit() or 0)
                if _equity > 0:
                    _capped = cap_margin_by_concentration(sym, margin, positions, _equity, _mm)
                    if _capped < margin - 1e-9:
                        log_event(f'✂️ CONC CAP {sym}: маржа ${margin:.1f} → ${_capped:.1f} '
                                  f'(бюджет {MAX_RISK_PER_SYMBOL_PCT:.0%} от ${_equity:.0f})')
                        margin = _capped
            except Exception as e:
                log_event(f'⚠️ auto_entry: conc cap {type(e).__name__}: {e} — вход заблокирован')
                continue

            # Получаем BB для уровней входа
            bb2 = get_bb_data(sym, 'D')
            if not bb2:
                continue
            # Compute RSI for entry diagnostics (if not already in scored result)
            if s.get('rsi') is None:
                s['rsi'] = _calc_rsi(sym)
            # Дисконт от нижней BB: минимум из per-symbol и режимного (см. _entry_discount).
            sym_discount = _get_symbol_param(sym, 'entry_discount', 1.0)
            discount = _entry_discount(sym_discount, entry_discount_mult)
            _atr_level = 0.0
            try:
                from .position_sizing import get_atr as _get_atr_d
                _atr_level = float(_get_atr_d(sym, 'D') or 0)
            except Exception:
                _atr_level = 0.0
            # Живой рынок для потолка: bb2['cur'] — закрытие дневной свечи на
            # момент запроса, на сливе он отстаёт и лимитка встаёт выше рынка
            # (ONDO 22.12: PostOnly-режект). Клампим к биду — PostOnly не пересекает.
            _bid = _live_bid(sym)
            _ref_cur = _bid or bb2.get('cur')
            _slip = float(os.getenv('BYBIT_ENTRY_MAX_SLIP', str(_ENTRY_MAX_SLIP_DEFAULT)))
            price, _capped = _entry_level_price(bb2, discount, _ref_cur, _atr_level, _slip)
            _safe = post_only_safe_price(price, _bid)
            if _safe != price:
                log_event(f'📍 POST-ONLY CAP {sym}: уровень ${price:.4f} → '
                          f'${_safe:.4f} (выше бида ${_bid:.4f})')
                price = _safe
            if _capped:
                log_event(f'📍 ENTRY CAP {sym}: уровень ${bb2["lower"] * discount:.4f} → '
                          f'${price:.4f} (ближе к рынку ${_ref_cur}, '
                          f'предел {_slip * 100:.1f}%/1 ATR)')
            # плечо берём из того же источника, что apply_entry_leverage ниже:
            # литерал 3 расходился с конфигом при смене leverage
            lev = _strategy_leverage('Buy')
            notional = margin * lev
            qty = _qty_by_step(sym, notional / price)
            if qty is None:
                # Базовый размер (без множителя серии) не дотягивает до пола:
                # отдельная метка, чтобы пропуск не валился на streak.
                log_event(_sizing_floor_message(sym, margin, lev, price))
                continue
            # ── v4: Streak size multiplier — половинный размер при 3+ лосях ──
            skipped_by_streak = False
            try:
                from bybit_ws.journal.self_learn import get_streak_status
                streak = get_streak_status()
                mult = streak.get("size_multiplier", 1.0)
                if mult < 1.0:
                    q2 = _qty_by_step(sym, notional * mult / price)
                    if q2 is None:
                        _step, _min_qty, _floored = _qty_limits_for_message(
                            sym, notional * mult / price)
                        log_event(_streak_skip_message(
                            sym, qty=_floored, min_qty=_min_qty, margin=margin,
                            lev=lev, mult=mult, price=price, step=_step))
                        skipped_by_streak = True
                    else:
                        qty = q2
                        log_event(f'⚠️ STREAK SIZE: {streak["consecutive_losses"]} losses → size ×{mult} → {qty}')
            except Exception as e:
                log_event(f'⚠️ auto_entry: streak size multiplier: {type(e).__name__}: {e}')
            if skipped_by_streak:
                continue

            if sym in positions:
                existing_val = positions[sym]['mark'] * positions[sym]['size']
                if existing_val + price * qty > MAX_POSITION_VALUE:
                    continue

            pos_data = bybit('GET', f'/v5/position/list?category=linear&settleCoin=USDT&symbol={sym}')
            idx = _resolve_long_idx(pos_data, sym)

            # ── Фаза 5.6: Ансамбль RF+LSTM+RL — стоит ли входить? ──
            ensemble_decision, _ens_skip = _ensemble_gate(sym, s, bb2, regime_name, regime_conf)
            if _ens_skip:
                continue

            # ── Повторная проверка: позиция могла появиться между снапшотом и ордером ──
            if not _duplicate_position_gate(sym):
                continue

            # ── Проверка свободных средств перед отправкой ордера ──
            if not _funds_gate(sym, margin):
                continue

            # ── Orderbook imbalance filter (27.06) ──
            if not _ob_gate(sym, s, regime_name):
                continue

            # ── Volume confirmation filter (28.06) ──
            if not _volume_gate(sym):
                continue

            # ── Фаза 6.8: Cross-model entry judge (Nemotron) ──
            if not _judge_gate(sym, s, price, bb2, regime_name):
                continue

            # ── Correlation-adjusted sizing (27.06) ──
            corr_sizer = _corr_gate(sym, positions)
            if corr_sizer < 0:
                continue
            # применяем решение корреляционного сайзинга (см. _apply_corr_sizing)
            margin, qty = _apply_corr_sizing(margin, qty, corr_sizer, price, _strategy_leverage('Buy'), sym)
            if qty is None:
                log_event(f'⚠️ {sym}: после corr-сайзинга размер < minOrderQty — вход пропущен')
                continue
            qty = float(qty)

            # ── Symbol concentration check (28.06.2026) ──
            # Не более MAX_RISK_PER_SYMBOL_PCT от депозита на один тикер
            try:
                from .risk_manager import check_symbol_concentration
                conc_ok, conc_reason, _conc_pct = check_symbol_concentration(sym, margin, positions)
                if not conc_ok:
                    log_event(f'⚠️ CONC BLOCK {sym}: {conc_reason}')
                    continue
            except Exception as e:
                log_event(f'⚠️ concentration check failed for {sym}: {e} — вход заблокирован')
                continue

            # ── Anti-chasing: блок LONG, если монета уже разогналась >CHASE_PCT% ──
            if not _chase_gate(sym):
                continue

            # ── Anti-overtrading: дневной лимит LONG-входов ──
            if not _daily_limit_gate(sym):
                continue

            # ── Плечо стратегии на биржу ДО ордера (этап 2 аудита) ──
            lev = apply_entry_leverage(sym, 'Buy')

            # ── Pre-trade gate: детерминированные правила ПОСЛЕ стратегии ──
            # Порядок обязателен: гейт может только ужесточить вход, поэтому
            # стоит последним — на уже посчитанном qty и выставленном плече.
            # Любая ошибка → вход пропускается (fail-closed): сломанный гейт
            # не должен открывать сделки «как раньше».
            try:
                from .journal import calibration as _cal
                _gate_enforce = os.environ.get('BYBIT_GATE_ENFORCE', '0') == '1'
                # Сеть (kline, ATR, instruments-info) — ДО лока: иначе лок
                # символа держится на сетевом вызове и цикл встаёт в очередь.
                _gate_ctx = _gate_market_context(sym)
                _lock_dir = os.path.join(DATA_DIR, 'locks')
                os.makedirs(_lock_dir, exist_ok=True)
                _lock_fh = open(_gate_lock_path(sym), 'w')  # noqa: SIM115 — закрывается в finally под flock
                try:
                    fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    _lock_fh.close()
                    log_event(f'⛔ GATE LOCK {sym}: символ уже проверяется другим циклом — вход пропущен')
                    continue
                try:
                    _gate_res, _gate_plan = _gate_check_for_long(sym, price, bb2, _gate_ctx)
                    _gate_verdict = _gate_res['verdict']
                    _gate_reasons = '; '.join(_gate_res['reasons']) or '—'
                    if _gate_enforce and _gate_verdict == 'NO-GO':
                        log_event(f'🧮 GATE {sym}: NO-GO — {_gate_reasons}')
                        continue
                    if _gate_enforce and _gate_verdict == 'GO SMALLER':
                        _gate_qty = float(_gate_res['qty'] or 0)
                        if _gate_qty < qty:
                            log_event(f'🧮 GATE {sym}: GO SMALLER — qty {qty} → {_gate_qty} '
                                      f'({_gate_reasons})')
                            qty = _gate_qty
                        else:
                            log_event(f'🧮 GATE {sym}: GO SMALLER — стратегия меньше гейта '
                                      f'({qty} vs {_gate_qty}), оставляем {qty}')
                    else:
                        log_event(f'🧮 GATE [log] {sym}: {_gate_verdict} — {_gate_reasons}')
                    # прогноз в журнал калибровки — независимо от режима
                    try:
                        _cal.record_call({
                            'symbol': sym, 'side': 'long',
                            'entry': price,
                            'stop': _gate_plan['stop'],
                            'target': _gate_plan['target'],
                            'p_win': _gate_plan.get('p_win', 0.5),
                            'gate_verdict': _gate_verdict,
                            'qty': qty,
                        })
                    except Exception as _je:
                        # журнал не блокирует вход: это телеметрия, не риск
                        log_event(f'⚠️ GATE JOURNAL {sym}: {type(_je).__name__}: {_je}')
                finally:
                    fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_UN)
                    _lock_fh.close()
            except Exception as _ge:
                log_event(f'⛔ GATE ERROR {sym}: {type(_ge).__name__}: {_ge} — вход пропущен')
                continue

            # PostOnly: вход только maker-ом (0.02% вместо 0.055%). Если ордер
            # пересекает спред, биржа его отклоняет — вход теряется, а не
            # оплачивается taker-комиссией. Замер: fee_stats.py
            _entry_link = f'ae_{sym.lower()}_{int(time.time())}'
            result = place_order(sym, 'Buy', 'Limit', qty, price,
                                 position_idx=idx, time_in_force='PostOnly',
                                 order_link_id=_entry_link)
            if result and result.get('retCode') != 0:
                log_event(f'⛔ POST-ONLY LONG {sym}: {result.get("retMsg", "?")} — вход не открыт')
            _entered = bool(result and result.get('retCode') == 0)
            if _entered:
                # retCode 0 ≠ ордер жив: PostOnly, пересекающий спред, биржа
                # отбивает сразу (orderStatus=Cancelled, rejectReason=…).
                _oid = ((result.get('result') or {}).get('orderId') or '')
                _st = _order_state(sym, order_id=_oid) if _oid else {}
                if order_rejected(_st):
                    log_event(f'⛔ POST-ONLY LONG {sym}: '
                              f'{_st.get("rejectReason") or "Cancelled"} — вход не открыт')
                    _entered = False
            if _entered:
                # режим символа запоминаем по факту принятого ордера
                learn_position_idx(sym, idx)
                # ── Сверка фактического плеча (mismatch → алерт) ──
                verify_leverage(sym, lev)
                # ── Фаза 4.3.2: Telegram-алерт при входе ──
                mtf_info = ''
                if 'mtf' in s:
                    mtf = s['mtf']
                    bonus = ''
                    if mtf['confluence'] == 3:
                        bonus = ' +50%'
                    elif mtf['confluence'] == 2:
                        bonus = ' +15%'
                    mtf_info = f' | MTF:{mtf["confluence"]}/3({mtf["strength"]}{bonus})'
                regime_info = format_regime_tag(regime_name)
                rl_info = f' | 🧠{ensemble_decision}' if ensemble_decision else ''

                entries.append(
                    f'🤖 Авто-вход {sym} @ ${price:.4f} — {qty} шт, плечо {lev}x '
                    f'(score={s["score"]}/{s["max_score"]} BB={s["bb_pos"]:.0f}% {s["breakdown"]}{mtf_info}{regime_info}{rl_info})'
                )
                # Алерт входа шлёт main_async после risk_check (add_alert + send_telegram_alert).
                # Не дублировать здесь: до risk-гейта алерт соврёт, если вход заблокируют.
                log_event(f'Авто-вход {sym} @ ${price:.4f} score={s["score"]} BB={s["bb_pos"]:.0f}%')
                # ── Вход в trade_history — только по факту исполнения ──
                # (settle_pending_entries в начале следующего скана).
                # Здесь — pending: лимитка может сняться по TTL, и тогда
                # «входа» не было; до 22.12 запись шла по постановке и
                # накручивала 6/6 дневного лимита при нуле исполнений.
                try:
                    entry_reason = f'score={s.get("score")}/{s.get("max_score")} BB={s.get("bb_pos"):.0f}%'
                    if 'mtf' in s:
                        entry_reason += f' MTF={s["mtf"]["confluence"]}/3'
                    if regime_name != 'NEUTRAL':
                        entry_reason += f' regime={regime_name}'
                    if ensemble_decision:
                        entry_reason += f' RL={ensemble_decision}'
                    add_pending_entry(_entry_link, {
                        'symbol': sym, 'side': 'Buy', 'strategy': 'bollinger_grid',
                        'price': price, 'qty': qty,
                        'bb_pct': s.get('bb_pos'), 'rsi': s.get('rsi'),
                        'entry_reason': entry_reason, 'score': s.get('score'),
                        'min_score': s.get('max_score'), 'regime': regime_name,
                        'funding': s.get('funding'),
                        'confluence': (s.get('mtf') or {}).get('confluence'),
                        'leverage': lev, 'margin': margin, 'ts': time.time(),
                    })
                except Exception as e:
                    log_event(f'⚠️ entry pending failed for {sym}: {e}')
                # ── Canary: маркируем вход для последующего матчинга при закрытии ──
                try:
                    from bybit_ws.journal.self_learn import (
                        mark_canary_entry,
                        should_use_canary,
                    )
                    if should_use_canary():
                        mark_canary_entry(sym, 'buy', time.time())
                except Exception as e:
                    log_event(f'⚠️ auto_entry: canary entry mark: {type(e).__name__}: {e}')
                # ── Bandit: фиксируем руку, которая решала по этому входу ──
                try:
                    from bybit_ws.journal.self_learn import record_arm_assignment
                    _arm = _SCAN_ARMS.pop((sym, 'buy'), None)
                    if _arm:
                        record_arm_assignment(sym, 'buy', time.time(), _arm[0], _arm[1])
                except Exception as e:
                    log_event(f'⚠️ auto_entry: bandit arm assignment: {type(e).__name__}: {e}')
                # -- Фаза 5.3: A/B-тест стратегий (успешный вход) --
                _record_ab_entry(sym, s, price, qty)
            elif result is None:
                # API не ответил — проверяем, не ушёл ли ордер на биржу
                orders_check = bybit('GET', f'/v5/order/realtime?category=linear&symbol={sym}&limit=1')
                if orders_check and orders_check.get('retCode') == 0:
                    open_orders = orders_check['result'].get('list', [])
                    if open_orders:
                        log_event(f'⚠️ Авто-вход {sym}: API таймаут но ордер создан — проверь вручную')
                        add_alert('ENTRY',
                            f'⚠️ LONG {sym}: ордер ушёл без подтверждения (таймаут API) — проверь!'
                        )
                # -- Фаза 5.3: A/B-тест стратегий --
                _record_ab_entry(sym, s, price, qty)
        except Exception as e:
            log_event(f'⚠️ auto_entry {sym}: {e}')
            continue

    return entries
