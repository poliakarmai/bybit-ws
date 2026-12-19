"""
risk_manager.py — Глобальный risk-менеджмент (Фаза 6.7).

Модули:
  - Глобальный daily PnL (сумма по всем позициям + закрытые сделки за сегодня)
  - Корреляционная матрица позиций (запрет входа если новый тикер коррелирует >0.8)
  - Circuit breaker: если daily PnL достиг 80% лимита — только закрытие, без новых входов
  - Dynamic max_positions: авто-ограничение от волатильности рынка
"""

import json
import logging
import math
import os
import time
from datetime import UTC, datetime
from pathlib import Path

_log = logging.getLogger('bybit.risk_manager')

# ── Config singleton (ленивая загрузка, failsafe) ─────────────────────────
_cfg_instance = None


class _FailsafeConfig:
    """Заглушка Config с дефолтными значениями risk — fallback при ошибке импорта."""
    @property
    def risk(self):
        """Возвращает захардкоженные risk-дефолты для аварийного режима.

        Создаёт новый dict на каждый вызов (мутировать результат бессмысленно —
        следующий вызов вернёт исходные значения). Это не чтение из конфига:
        метод существует только чтобы `_get_config()` мог отдать рабочий объект,
        если `Config()` не загрузился; при этом `banned_symbols` всегда пуст,
        то есть запрещённые символы в сейф-режиме НЕ применяются, а
        `max_daily_loss` равен 50 — дневной лимит убытка становится другим,
        чем в боевом конфиге.
        """
        return {
            'banned_symbols': [],
            'max_daily_loss': 50,
        }


def _get_config():
    """Ленивая загрузка Config. При ошибке — логирует и возвращает _FailsafeConfig."""
    global _cfg_instance
    if _cfg_instance is not None:
        return _cfg_instance
    try:
        from .config import Config
        _cfg_instance = Config()
    except Exception as e:
        _log.error(f'risk_manager: Config load failed, using failsafe defaults: {e}')
        _cfg_instance = _FailsafeConfig()
    return _cfg_instance


# ── Пути ──────────────────────────────────────────────────────────────────
DATA_DIR = Path.home() / ".local" / "share" / "bybit-ws"
RISK_STATE_FILE = DATA_DIR / "risk_manager.json"


def _get_wallet_balance() -> dict | None:
    """Баланс счёта (USD) для риск-проверок.

    Берём уровень СЧЁТА, не монеты USDT: в UTA USDT-баланс отрицательный,
    когда средства в других монетах (30.10.2026: coin USDT equity −2.94 при
    account equity $500.86) → концентрация получала equity<=0 и fail-closed
    резала все входы. WS-кеш кошелька тоже по-монетный — для account-итогов
    не годится.
    """
    try:
        from .api import bybit
        data = bybit('GET', '/v5/account/wallet-balance?accountType=UNIFIED')
        if data and isinstance(data, dict) and data.get('retCode') == 0:
            acc = (data['result'].get('list') or [{}])[0]
            equity = acc.get('totalEquity') or acc.get('totalWalletBalance')
            if equity is not None:
                return {
                    'availableBalance': acc.get('totalAvailableBalance') or equity,
                    'equity': equity,
                    'totalWalletBalance': acc.get('totalWalletBalance') or equity,
                }
    except Exception as e:
        log_event(f'⚠️ risk_manager: account wallet balance: {type(e).__name__}: {e}')

    return None

# ── Константы ─────────────────────────────────────────────────────────────
from .alerts import log_event
from .correlation import (
    CORRELATION_THRESHOLD,  # дедупликация: источник в correlation.py
)

CIRCUIT_BREAKER_PCT = 0.80         # 80% от дневного лимита → circuit breaker
DEFAULT_MAX_POSITIONS = 12          # базовый лимит позиций
HIGH_VOLATILITY_MAX_POSITIONS = 5   # лимит при высокой волатильности
VOLATILITY_WINDOW_DAYS = 7         # окно для расчёта волатильности
MAX_RISK_PER_SYMBOL_PCT = 0.05     # 5% от депозита на один символ (28.06.2026)

# ── Внутреннее состояние ─────────────────────────────────────────────────
_circuit_breaker_active = False
_circuit_breaker_ts = 0.0
_circuit_breaker_reason = ""
_cb_restored = False


def _cb_persist():
    """Сохранить состояние CB на диск — рестарт не должен снимать блокировку."""
    try:
        _st = _load_risk_state()
        _st['circuit_breaker'] = {'active': _circuit_breaker_active,
                                  'ts': _circuit_breaker_ts,
                                  'reason': _circuit_breaker_reason}
        _save_risk_state(_st)
    except Exception as e:
        _log.warning(f'CB persist: {e}')


def _cb_restore():
    """Восстановить CB из risk_state.json после старта процесса."""
    global _circuit_breaker_active, _circuit_breaker_ts, _circuit_breaker_reason
    _st = (_load_risk_state() or {}).get('circuit_breaker') or {}
    if _st.get('active'):
        _circuit_breaker_active = True
        _circuit_breaker_ts = float(_st.get('ts') or time.time())
        _circuit_breaker_reason = str(_st.get('reason') or 'restored after restart')
        _log.warning(f'Circuit breaker восстановлен после рестарта: {_circuit_breaker_reason}')


# ═══════════════════════════════════════════════════════════════════════════
# Symbol Concentration Check (28.06.2026)
# ═══════════════════════════════════════════════════════════════════════════

def check_symbol_concentration(symbol: str, new_margin: float, positions: dict) -> tuple:
    """Проверить, не превышает ли риск на один символ MAX_RISK_PER_SYMBOL_PCT от депозита.
    
    Args:
        symbol: тикер
        new_margin: маржа новой позиции в USDT
        positions: текущие позиции {symbol: {..., margin, ...}}
    
    Returns:
        (allowed: bool, reason: str, total_margin_pct: float)
    """
    def _dec(allowed: bool, reason: str, pct: float, total_margin: float = 0.0,
             equity: float = 0.0) -> tuple:
        """Записать решение в журнал (#7) и вернуть его вызывающему."""
        _log_decision(symbol, 'concentration', allowed, reason,
                      margin=total_margin or new_margin, equity=equity)
        return allowed, reason, pct

    wallet = _get_wallet_balance()
    # fail-closed: «не смог проверить» ≠ «проверка пройдена»
    if not wallet:
        return _dec(False, 'Концентрация: баланс недоступен — вход заблокирован', 0.0)

    try:
        total_equity = float(wallet.get('equity', 0))
    except (TypeError, ValueError):
        return _dec(False, 'Концентрация: equity не число — вход заблокирован', 0.0)

    if total_equity <= 0:
        return _dec(False, f'Концентрация: equity={total_equity} — вход заблокирован', 0.0,
                    equity=total_equity)
    
    # Суммируем маржу по всем позициям этого символа
    existing_margin = 0.0
    for sym, p in positions.items():
        if sym == symbol:
            existing_margin += float(p.get('margin', 0) or 0)
    
    total_margin = existing_margin + new_margin
    risk_pct = total_margin / total_equity

    # Кап не может быть жёстче биржевого минимума: на депозите $63 5% = $3.15,
    # а min_margin = $5 → без этой оговорки не проходит НИ ОДИН вход.
    # Правило: минимальный лот разрешён всегда, всё сверх него — по проценту.
    floor_margin = 0.0
    try:
        from .position_sizing import _FB_MIN_MARGIN
        from .position_sizing import _p as _ps_p
        floor_margin = float(_ps_p('min_margin', _FB_MIN_MARGIN))
    except Exception as e:
        log_event(f'⚠️ risk_manager: min_margin floor load: {type(e).__name__}: {e}')

    if risk_pct > MAX_RISK_PER_SYMBOL_PCT and total_margin > floor_margin:
        return _dec(False, (
            f'Концентрация {symbol}: ${total_margin:.1f} / ${total_equity:.0f} = '
            f'{risk_pct:.1%} > {MAX_RISK_PER_SYMBOL_PCT:.0%} лимита'
        ), risk_pct, total_margin, total_equity)

    return _dec(True, '', risk_pct, total_margin, total_equity)


def cap_margin_by_concentration(symbol: str, margin: float, positions: dict,
                                equity: float, min_margin: float) -> float:
    """Урезать маржу до бюджета концентрации, а не блокировать вход.

    Зачем: на маленьком счёте (equity $65) бюджет 5% = $3.25, а биржевой
    минимальный лот — маржа $5. Минимальный лот разрешён всегда (см.
    check_symbol_concentration), но множители размера поверх него
    (confluence ×1.5 и т.п.) превращали легальный минимальный лот в
    «сверх нормы» — и вход резался целиком, хотя %-лимит нарушала только
    добавка. Здесь добавка снимается, лот остаётся.

    Аргументы, которые нельзя получить тут (equity, min_margin) передаются
    вызывающим: функция остаётся чистой и без сети.

    Возвращает маржу ≤ cap; если маржа уже в бюджете — без изменений.
    """
    try:
        existing = 0.0
        for sym, p in (positions or {}).items():
            if sym == symbol:
                existing += float((p or {}).get('margin', 0) or 0)
        budget = MAX_RISK_PER_SYMBOL_PCT * float(equity) - existing
        cap = max(float(min_margin), budget)
        return min(float(margin), cap) if cap > 0 else float(margin)
    except (TypeError, ValueError):
        return float(margin)


def _load_risk_state() -> dict:
    """Загрузить состояние risk-менеджера из JSON."""
    try:
        if RISK_STATE_FILE.exists():
            with open(RISK_STATE_FILE) as f:
                return json.load(f)
    except Exception as e:
        _log.warning(f'risk_manager load: {e}')
    return {}


def _save_risk_state(state: dict):
    """Сохранить состояние risk-менеджера в JSON."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = str(RISK_STATE_FILE) + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(state, f, indent=2, default=str)
        os.replace(tmp, str(RISK_STATE_FILE))
    except Exception as e:
        _log.warning(f'risk_manager save: {e}')


def _today_key() -> str:
    """Ключ сегодняшнего дня (YYYY-MM-DD)."""
    return datetime.now(UTC).strftime('%Y-%m-%d')


# ═══════════════════════════════════════════════════════════════════════════
# Daily PnL
# ═══════════════════════════════════════════════════════════════════════════

def get_daily_pnl() -> dict:
    """Рассчитать daily PnL: unrealized + realized за сегодня.

    Returns:
        {
            'date': 'YYYY-MM-DD',
            'unrealized_pnl': float,   # сумма unrealized PnL по всем позициям
            'realized_pnl': float,     # закрытые сделки за сегодня
            'total_pnl': float,        # unrealized + realized
            'position_count': int,
        }
    """
    result = {
        'date': _today_key(),
        'unrealized_pnl': 0.0,
        'realized_pnl': 0.0,
        'total_pnl': 0.0,
        'position_count': 0,
    }

    # Unrealized PnL: из positions.json
    try:
        positions_file = DATA_DIR / "positions.json"
        if positions_file.exists():
            with open(positions_file) as f:
                positions = json.load(f)
            if isinstance(positions, dict):
                for p in positions.values():
                    if isinstance(p, dict):
                        result['unrealized_pnl'] += float(p.get('upnl', 0) or 0)
                result['position_count'] = len(positions)
    except Exception as e:
        _log.debug(f'get_daily_pnl positions: {e}')

    # Realized PnL: из trade_history (SSOT). Раньше читался metrics.json['pnl_total'],
    # которого никто не пишет → realized всегда был 0, и circuit breaker видел только unrealized.
    try:
        from .state_db import StateDB
        day_start = int(datetime.combine(datetime.now(UTC).date(), datetime.min.time(), tzinfo=UTC).timestamp())
        row = StateDB().conn.execute(
            'SELECT COALESCE(SUM(pnl), 0) FROM trade_history WHERE closed_at >= ?',
            (day_start,)).fetchone()
        result['realized_pnl'] = float(row[0] or 0)
    except Exception as e:
        _log.warning(f'get_daily_pnl realized (trade_history): {e}')

    result['total_pnl'] = result['realized_pnl'] + result['unrealized_pnl']  # realized + unrealized
    result['total_pnl'] = round(result['total_pnl'], 2)
    result['unrealized_pnl'] = round(result['unrealized_pnl'], 2)
    result['realized_pnl'] = round(result['realized_pnl'], 2)

    return result


# ═══════════════════════════════════════════════════════════════════════════
# Корреляционная матрица
# ═══════════════════════════════════════════════════════════════════════════

def check_new_entry_correlation(
    positions: dict,
    new_symbol: str,
    new_side: str = 'Buy',
) -> tuple[bool, str]:
    """Проверить, можно ли войти в новый тикер по корреляции.

    Запрещает вход, если новый тикер коррелирует >0.8 с существующей
    позицией того же направления (LONG+LONG или SHORT+SHORT).

    Args:
        positions: dict {symbol: position_data}
        new_symbol: тикер для входа
        new_side: 'Buy' (LONG) или 'Sell' (SHORT)

    Returns:
        (allowed: bool, reason: str)
    """
    if not positions or len(positions) < 1:
        return True, ''

    # Загружаем последний correlation snapshot
    corr_snapshot = _load_correlation_snapshot()
    if not corr_snapshot:
        return True, ''  # нет данных — разрешаем

    flagged = corr_snapshot.get('flagged', [])
    if not flagged:
        return True, ''

    # Ищем корреляции с new_symbol
    blocked_pairs = []
    for s1, s2, r in flagged:
        if new_symbol in (s1, s2):
            other = s2 if new_symbol == s1 else s1
            # Проверяем, есть ли позиция по другому символу
            if other in positions:
                other_pos = positions[other]
                other_side = other_pos.get('side', '')
                # Блокируем только если направления совпадают И корреляция положительная
                # (отрицательная корреляция = хедж = диверсификация, не концентрация)
                if other_side == new_side and r > 0:
                    blocked_pairs.append((other, r))

    if blocked_pairs:
        details = ', '.join(
            f'{s} (r={r:+.3f})' for s, r in blocked_pairs
        )
        return False, (
            f'Корреляция >{CORRELATION_THRESHOLD}: '
            f'{new_symbol} коррелирует с {details} — вход запрещён'
        )

    return True, ''


# ═══════════════════════════════════════════════════════════════════════════
# Cluster Risk (stage 1 — shadow mode)
# ═══════════════════════════════════════════════════════════════════════════

CLUSTER_CORR_THRESHOLD = 0.70        # pairs above this = same cluster
CLUSTER_RISK_PCT = 0.50              # cluster risk budget = 50% of max_daily_loss
CLUSTER_SNAPSHOT_MAX_AGE_SEC = 900   # snapshot older than this = stale
CLUSTER_SL_FALLBACK_FRAC = 0.50      # no SL price -> risk = margin * this


def _position_risk_usd(pos: dict) -> float:
    """$ loss if this position's SL is hit. size*|entry-stopLoss|, fallback margin*0.5."""
    try:
        size = float(pos.get('size', 0) or 0)
        entry = float(pos.get('entry', 0) or 0)
        sl = float(pos.get('stopLoss', 0) or 0)
        if sl:
            return abs(size * (entry - sl))
        margin = float(pos.get('margin', 0) or pos.get('positionIM', 0) or 0)
        return margin * CLUSTER_SL_FALLBACK_FRAC
    except Exception:
        return 0.0


def cluster_risk(
    positions: dict,
    new_symbol: str,
    new_side: str = 'Buy',
    config=None,
) -> dict:
    """Cluster risk accounting: correlated same-side positions count as ONE bet.

    Stage 1 — computes only; blocking decided by ``check_cluster_risk``.

    Returns:
        {
            'mode': 'off'|'shadow'|'enforce',
            'used_usd': float,        # cluster risk of existing members (excl. new)
            'budget_usd': float,
            'size_multiplier': float, # min(1.0, budget/used) when over budget, else 1.0
            'members': [str, ...],    # cluster symbols (existing positions)
            'max_corr': float,        # strongest correlation with new_symbol
            'stale': bool,            # snapshot too old / missing
            'reason': str,
        }
    """
    result = {
        'mode': 'off',
        'used_usd': 0.0,
        'portfolio_used_usd': 0.0,
        'budget_usd': 0.0,
        'size_multiplier': 1.0,
        'members': [],
        'max_corr': 0.0,
        'stale': False,
        'over': False,
        'reason': '',
    }
    try:
        cfg = config if config is not None else _get_config()
        risk_cfg = cfg.risk if hasattr(cfg, 'risk') else {}

        mode = str(risk_cfg.get('cluster_risk_mode', 'shadow'))
        result['mode'] = mode
        if mode == 'off':
            result['reason'] = 'cluster risk off'
            return result

        budget = float(risk_cfg.get('max_daily_loss', 50)) * float(
            risk_cfg.get('cluster_risk_pct', CLUSTER_RISK_PCT)
        )
        result['budget_usd'] = budget
        threshold = float(
            risk_cfg.get('cluster_corr_threshold', CLUSTER_CORR_THRESHOLD)
        )
        max_age = float(
            risk_cfg.get('cluster_snapshot_max_age_sec', CLUSTER_SNAPSHOT_MAX_AGE_SEC)
        )

        if not positions:
            result['reason'] = 'no positions'
            return result

        snapshot = _load_correlation_snapshot()
        if not snapshot:
            result['stale'] = True
            result['reason'] = 'no correlation snapshot'
            return result

        # Staleness: parse ISO timestamp; missing/unparseable/too old → stale.
        ts = snapshot.get('timestamp')
        age = None
        if ts:
            try:
                age = (datetime.now(UTC) - datetime.fromisoformat(str(ts))).total_seconds()
            except Exception: age = None
        if age is None or age > max_age:
            result['stale'] = True
            result['reason'] = 'stale snapshot'
            return result

        pairs = snapshot.get('pairs', []) or []
        if not pairs:
            result['reason'] = 'no correlation pairs'
            return result

        members = []
        max_corr = 0.0
        for pair in pairs:
            try:
                s1, s2, r = pair[0], pair[1], float(pair[2])
            except Exception:  # noqa: S112 — намеренный skip битой записи
                continue
            if new_symbol not in (s1, s2):
                continue
            other = s2 if new_symbol == s1 else s1
            other_pos = positions.get(other)
            if not isinstance(other_pos, dict):
                continue
            # same side + positive correlation above threshold = same cluster
            if other_pos.get('side') != new_side:
                continue
            if r <= threshold:
                continue
            members.append(other)
            max_corr = max(max_corr, r)

        result['members'] = members
        result['max_corr'] = max_corr

        used = sum(_position_risk_usd(positions[m]) for m in members)
        result['used_usd'] = used

        # Portfolio slice: total risk of ALL same-side positions (correlation-independent).
        # Catches the measured hole: 7 correlated LONGs risking $44.73 vs $25 budget,
        # where any single cluster (e.g. SOL+DOGE+XLM+XRP) is only ~$15.
        portfolio_used = 0.0
        for p in positions.values():
            if isinstance(p, dict) and p.get('side') == new_side:
                portfolio_used += _position_risk_usd(p)
        result['portfolio_used_usd'] = portfolio_used

        over_cluster = bool(members) and used > budget
        over_portfolio = portfolio_used > budget
        result['over'] = over_cluster or over_portfolio

        if result['over']:
            peak = max(used, portfolio_used)
            result['size_multiplier'] = min(1.0, budget / peak) if peak > 0 else 1.0
            parts = []
            if over_cluster:
                parts.append(
                    f'cluster ${used:.2f} ({len(members)} correlated: {", ".join(members)})'
                )
            if over_portfolio:
                parts.append(f'portfolio ${portfolio_used:.2f}')
            result['reason'] = (
                f'Cluster risk ${max(used, portfolio_used):.2f} / ${budget:.2f} '
                f'[{"; ".join(parts)}]'
            )
        else:
            result['size_multiplier'] = 1.0
            result['reason'] = ''
        return result
    except Exception as e:
        result['reason'] = f'cluster check error: {e}'
        return result


def check_cluster_risk(
    positions: dict,
    new_symbol: str,
    new_side: str = 'Buy',
    config=None,
) -> tuple[bool, str]:
    """Gate used by check(). Blocks ONLY when mode == 'enforce' and the cluster is
    over budget — where "over" (`cluster_risk()['over']`) means cluster used_usd >
    budget OR the whole same-side portfolio > budget. Так блокируется и портфельный
    перегруз, не только кластерный.

    In 'shadow' mode always returns (True, reason) and logs via log_event.
    Fail-open (allowed) on: no positions, no snapshot, stale snapshot, empty pairs,
    any exception.
    """
    try:
        r = cluster_risk(positions, new_symbol, new_side, config)
        mode = r.get('mode', 'shadow')
        reason = r.get('reason', '') or ''

        if mode == 'off':
            return True, reason

        over = bool(r.get('over'))

        # log_event at most once per call, only when over budget or stale
        if over or r.get('stale'):
            try:
                from .alerts import log_event
                log_event(f'⚠️ Cluster risk ({mode}): {reason}')
            except Exception as e:
                log_event(f'⚠️ risk_manager: cluster risk log_event: {type(e).__name__}: {e}')

        if over and mode == 'enforce':
            return False, reason
        return True, reason
    except Exception as e:
        return True, f'cluster check error: {e}'


def _load_correlation_snapshot() -> dict | None:
    """Загрузить последний correlation snapshot."""
    corr_file = DATA_DIR / "correlation.json"
    if not corr_file.exists():
        return None
    try:
        with open(corr_file) as f:
            return json.load(f)
    except Exception:
        return None


def get_correlation_matrix() -> dict:
    """Получить текущую корреляционную матрицу позиций.

    Returns:
        {
            'pairs': [...],
            'flagged': [...],
            'position_count': int,
            'timestamp': str,
            'threshold': float,
        }
    """
    snapshot = _load_correlation_snapshot()
    if snapshot:
        return {
            'pairs': snapshot.get('pairs', []),
            'flagged': snapshot.get('flagged', []),
            'position_count': snapshot.get('position_count', 0),
            'timestamp': snapshot.get('timestamp', ''),
            'threshold': snapshot.get('threshold', CORRELATION_THRESHOLD),
        }
    return {
        'pairs': [],
        'flagged': [],
        'position_count': 0,
        'timestamp': '',
        'threshold': CORRELATION_THRESHOLD,
    }


# ═══════════════════════════════════════════════════════════════════════════
# Circuit Breaker
# ═══════════════════════════════════════════════════════════════════════════

def check_circuit_breaker(config=None) -> tuple[bool, str]:
    """Проверить состояние circuit breaker.

    Если daily PnL >= 80% от max_daily_loss — активируем circuit breaker.
    В режиме circuit breaker: только закрытие позиций, без новых входов.

    Args:
        config: Config-объект (опционально)

    Returns:
        (breaker_active: bool, reason: str)
    """
    global _circuit_breaker_active, _circuit_breaker_ts, _circuit_breaker_reason, _cb_restored

    if not _cb_restored:
        _cb_restored = True
        _cb_restore()

    # Загружаем конфиг
    try:
        if config is None:
            from .config import Config
            config = Config()
        risk_cfg = config.risk if hasattr(config, 'risk') else {}
        max_daily_loss = float(risk_cfg.get('max_daily_loss', 50))
    except Exception:
        max_daily_loss = 50.0

    # Если уже активен — не сбрасываем до конца дня
    if _circuit_breaker_active:
        # Проверяем: новый день — автосброс
        today = _today_key()
        breaker_date = datetime.fromtimestamp(_circuit_breaker_ts, UTC).strftime('%Y-%m-%d')
        if breaker_date != today:
            _circuit_breaker_active = False
            _circuit_breaker_reason = ''
            _log.info('Circuit breaker: новый день — автосброс')
            _cb_persist()
            return False, ''
        return True, _circuit_breaker_reason

    # Проверяем daily PnL
    daily = get_daily_pnl()
    total_pnl = daily['total_pnl']
    threshold = max_daily_loss * CIRCUIT_BREAKER_PCT  # 80% лимита

    if total_pnl <= -threshold:
        _circuit_breaker_active = True
        _circuit_breaker_ts = time.time()
        _circuit_breaker_reason = (
            f'Circuit Breaker: daily PnL ${total_pnl:.2f} достиг '
            f'{CIRCUIT_BREAKER_PCT*100:.0f}% лимита (${threshold:.2f} из ${max_daily_loss:.2f}). '
            f'Только закрытие позиций, новые входы запрещены.'
        )
        _log.warning(_circuit_breaker_reason)
        _cb_persist()
        return True, _circuit_breaker_reason

    return False, ''


def is_circuit_breaker_active() -> bool:
    """Активен ли circuit breaker прямо сейчас."""
    return _circuit_breaker_active


def reset_circuit_breaker() -> dict:
    """Сбросить circuit breaker (ручной сброс).

    Returns:
        {'status': 'ok', 'was_active': bool, 'message': str}
    """
    global _circuit_breaker_active, _circuit_breaker_reason
    was_active = _circuit_breaker_active
    _circuit_breaker_active = False
    _circuit_breaker_reason = ''
    _cb_persist()
    _log.info('Circuit breaker: ручной сброс')
    return {
        'status': 'ok',
        'was_active': was_active,
        'message': 'Circuit breaker сброшен. Новые входы разрешены.',
    }


def get_circuit_breaker_status() -> dict:
    """Получить статус circuit breaker.

    Returns:
        {
            'active': bool,
            'reason': str,
            'activated_at': float (timestamp) or None,
            'max_daily_loss': float,
            'daily_pnl': float,
            'threshold_pct': float,
            'can_auto_reset': bool,
        }
    """
    try:
        from .config import Config
        risk_cfg = Config().risk
        max_daily_loss = float(risk_cfg.get('max_daily_loss', 50))
    except Exception:
        max_daily_loss = 50.0

    daily = get_daily_pnl()

    # Проверяем авто-сброс (новый день)
    can_auto_reset = False
    if _circuit_breaker_active and _circuit_breaker_ts > 0:
        breaker_date = datetime.fromtimestamp(_circuit_breaker_ts, UTC).strftime('%Y-%m-%d')
        if breaker_date != _today_key():
            can_auto_reset = True

    return {
        'active': _circuit_breaker_active,
        'reason': _circuit_breaker_reason if _circuit_breaker_active else '',
        'activated_at': _circuit_breaker_ts if _circuit_breaker_active else None,
        'max_daily_loss': max_daily_loss,
        'daily_pnl': daily['total_pnl'],
        'daily_unrealized_pnl': daily['unrealized_pnl'],
        'daily_realized_pnl': daily['realized_pnl'],
        'threshold_pct': CIRCUIT_BREAKER_PCT,
        'threshold_value': round(max_daily_loss * CIRCUIT_BREAKER_PCT, 2),
        'can_auto_reset': can_auto_reset,
    }


# ═══════════════════════════════════════════════════════════════════════════
# Dynamic Max Positions
# ═══════════════════════════════════════════════════════════════════════════

# Кеш для dynamic_max_positions
_VOLATILITY_CACHE = {'value': None, 'ts': 0, 'ttl': 3600}  # кеш 1 час


def get_dynamic_max_positions() -> dict:
    """Рассчитать динамический лимит позиций от волатильности рынка.

    Использует BTC как прокси волатильности рынка.
    Высокая волатильность → меньше позиций.
    Низкая волатильность → стандартный лимит.

    Returns:
        {
            'max_positions': int,
            'base_max': int,
            'high_volatility_max': int,
            'volatility': float | None,
            'volatility_level': 'low' | 'normal' | 'high',
            'method': str,
        }
    """
    now = time.time()
    cache = _VOLATILITY_CACHE

    # Проверяем кеш
    if (cache['value'] is not None and
            now - cache['ts'] < cache['ttl']):
        return dict(cache['value'])

    # Загружаем конфиг
    try:
        from .config import Config
        cfg = Config()
        base_max = int(cfg.risk.get('max_long_positions', DEFAULT_MAX_POSITIONS))
    except Exception:
        base_max = DEFAULT_MAX_POSITIONS

    volatility = None
    volatility_level = 'normal'
    max_pos = base_max

    # Пытаемся получить волатильность BTC
    try:
        from .correlation import fetch_klines
        # Используем daily свечи за VOLATILITY_WINDOW_DAYS дней
        btc_prices = fetch_klines('BTCUSDT', interval='D', limit=VOLATILITY_WINDOW_DAYS + 1)
        if btc_prices and len(btc_prices) >= 3:
            # Рассчитываем дневную волатильность (среднее |return|)
            returns = [
                abs(math.log(btc_prices[i] / btc_prices[i - 1]))
                for i in range(1, len(btc_prices))
            ]
            volatility = sum(returns) / len(returns)  # средняя abs log-return

            # Классификация волатильности
            if volatility > 0.05:       # >5% средняя дневная волатильность
                volatility_level = 'high'
                max_pos = HIGH_VOLATILITY_MAX_POSITIONS
            elif volatility > 0.02:     # 2-5%
                volatility_level = 'normal'
                max_pos = base_max
            else:                        # <2%
                volatility_level = 'low'
                max_pos = base_max       # при низкой — стандартный лимит
    except Exception as e:
        _log.debug(f'dynamic_max_positions BTC fetch: {e}')

    result = {
        'max_positions': max_pos,
        'base_max': base_max,
        'high_volatility_max': HIGH_VOLATILITY_MAX_POSITIONS,
        'volatility': round(volatility, 6) if volatility is not None else None,
        'volatility_level': volatility_level,
        'method': 'btc_proxy' if volatility is not None else 'default',
    }

    # Кешируем
    cache['value'] = result
    cache['ts'] = now

    return result


# ═══════════════════════════════════════════════════════════════════════════
# Главная проверка risk_manager
# ═══════════════════════════════════════════════════════════════════════════

def _log_decision(symbol, check, passed, reason='', margin=0.0, equity=0.0):
    """Записать решение риск-проверки в журнал SQLite (#7).

    Ошибка журнала не должна ломать торговлю: аудит вторичен к решению.
    equity по умолчанию 0: баланс есть только там, где его уже запросили
    (концентрация), остальные проверки не тянут лишний REST-вызов.

    BYBIT_LOG_SILENT=1 (pytest) — не пишем В БОЕВУЮ state.db: тесты гоняют
    check() на фикстурах (BTCUSDT/FOOUSDT/AAAUSDT), из-за чего журнал замеров
    shadow-режима набирался запусками pytest (30.10.2026: 22 «срабатывания»).
    Тесты, которые проверяют сам журнал, инжектят временную БД (db.path != DB_PATH)
    — им гейт не мешает.
    """
    try:
        from .state_db import DB_PATH
        from .state_db import db as _db
        if (os.environ.get('BYBIT_LOG_SILENT') == '1'
                and getattr(_db, 'path', None) == DB_PATH):
            return
        _db.add_risk_decision(symbol, check, passed, reason, margin, equity)
    except Exception as e:
        _log.warning(f'risk_decisions journal: {e}')


def check(
    positions: dict,
    new_symbol: str | None = None,
    new_side: str | None = None,
    config=None,
) -> tuple[bool, str]:
    """Главная проверка риск-менеджера.

    Вызывается:
    - Перед каждым авто-входом (с new_symbol и new_side)
    - В начале каждого цикла (без new_symbol — только circuit breaker)

    Args:
        positions: dict {symbol: position_data}
        new_symbol: тикер для нового входа (None = проверка без входа)
        new_side: 'Buy' или 'Sell' для нового входа
        config: Config-объект (опционально)

    Returns:
        (allowed: bool, reason: str)
    """
    # ── 1. Circuit breaker ──
    breaker_active, breaker_reason = check_circuit_breaker(config)
    if breaker_active:
        # Оба случая (heartbeat и новый вход) возвращают одно и то же — один return.
        _log_decision(new_symbol, 'circuit_breaker', False, breaker_reason)
        return False, breaker_reason

    # Если нет нового входа — всё ок
    if new_symbol is None:
        return True, ''

    # ── 2. Anti-ludomania: 3 убытка подряд за час → блок 30 мин ──
    try:
        from .state_db import StateDB
        db = StateDB()
        cutoff = int(time.time()) - 3600  # последний час
        recent = db.conn.execute(
            "SELECT pnl FROM trade_history WHERE closed_at > ? ORDER BY id DESC LIMIT 3",
            (cutoff,)
        ).fetchall()
        if len(recent) >= 3 and all(r[0] is not None and r[0] < 0 for r in recent):
            total_loss = sum(r[0] for r in recent)
            reason = (
                f'🛑 Anti-ludomania: 3 убытка подряд за час (${total_loss:.2f}). '
                f'Пауза 30 минут.'
            )
            _log_decision(new_symbol, 'anti_ludomania', False, reason)
            return False, reason
    except Exception as e:
        from .alerts import log_event
        log_event(f'⚠️ anti-ludomania check failed: {e}')

    # ── 3. Проверка banned_symbols ──
    cfg = config if config is not None else _get_config()
    banned = cfg.risk.get('banned_symbols', []) if hasattr(cfg, 'risk') else []
    if new_symbol in banned:
        reason = f'{new_symbol} в бан-листе — вход запрещён'
        _log_decision(new_symbol, 'banned_symbol', False, reason)
        return False, reason

    # ── 3. Проверка max positions ──
    dyn_max = get_dynamic_max_positions()
    max_pos = dyn_max['max_positions']
    # Фаза 11 D1: заглушки _note_entry (size=0) не считаем позициями
    current_count = sum(1 for p in (positions or {}).values()
                        if isinstance(p, dict) and float(p.get('size', 0) or 0) > 0)
    if current_count >= max_pos:
        reason = (
            f'Достигнут лимит позиций: {current_count}/{max_pos} '
            f'(волатильность: {dyn_max["volatility_level"]})'
        )
        _log_decision(new_symbol, 'max_positions', False, reason)
        return False, reason

    # ── 4. Проверка корреляции ──
    if new_symbol and positions:
        corr_ok, corr_reason = check_new_entry_correlation(
            positions, new_symbol, new_side or 'Buy'
        )
        if not corr_ok:
            _log_decision(new_symbol, 'correlation', False, corr_reason)
            return False, corr_reason

    # ── 4b. Cluster risk (stage 1 — shadow mode) ──
    if new_symbol and positions:
        cluster_ok, cluster_reason = check_cluster_risk(positions, new_symbol, new_side or 'Buy', config)
        if not cluster_ok:
            _log_decision(new_symbol, 'cluster_risk', False, cluster_reason)
            return False, cluster_reason

    # ── 5. Проверка daily PnL (лимит) ──
    daily = get_daily_pnl()
    cfg = config if config is not None else _get_config()
    max_daily_loss = float(cfg.risk.get('max_daily_loss', 50))

    if daily['total_pnl'] <= -max_daily_loss:
        reason = (
            f'Дневной лимит убытка: ${daily["total_pnl"]:.2f} '
            f'(лимит ${max_daily_loss:.2f})'
        )
        _log_decision(new_symbol, 'daily_loss', False, reason)
        return False, reason

    # ── 6. Проверка максимальной маржи (динамическая) ──
    try:
        max_total_margin = float(cfg.risk.get('max_total_margin', 300))
        dynamic_pct = float(cfg.risk.get('dynamic_margin_pct', 0))
        
        # Динамический лимит: % от available balance
        if dynamic_pct > 0:
            wallet = _get_wallet_balance()
            if wallet and wallet.get('availableBalance'):
                avail = float(wallet['availableBalance'])
                dynamic_limit = round(avail * dynamic_pct / 100, 2)
                max_total_margin = max(max_total_margin, dynamic_limit)
        
        total_margin = sum(
            float(p.get('margin', 0) or p.get('positionIM', 0))
            for p in positions.values()
        ) if positions else 0
        if total_margin >= max_total_margin:
            reason = f'Лимит маржи: ${total_margin:.2f} / ${max_total_margin:.2f}'
            _log_decision(new_symbol, 'max_margin', False, reason, margin=total_margin)
            return False, reason
    except Exception as e:
        from .alerts import log_event
        log_event(f'⛔ RISK CHECK FAILED (margin limit): {e}')
        _log_decision(new_symbol, 'risk_check_failed', False, f'risk check failed: {e}')
        return False, f'risk check failed: {e}'

    _log_decision(new_symbol, 'all_passed', True)
    return True, ''


# ═══════════════════════════════════════════════════════════════════════════
# Полный отчёт
# ═══════════════════════════════════════════════════════════════════════════

def get_risk_full(positions: dict | None = None) -> dict:
    """Полный отчёт risk-менеджера.

    Returns:
        {
            'daily_pnl': {...},
            'circuit_breaker': {...},
            'correlation': {...},
            'dynamic_max_positions': {...},
            'limits': {...},
            'positions_summary': {...},
            'timestamp': str,
        }
    """
    if positions is None:
        try:
            positions_file = DATA_DIR / "positions.json"
            if positions_file.exists():
                with open(positions_file) as f:
                    positions = json.load(f)
            else:
                positions = {}
        except Exception:
            positions = {}

    # Конфиг
    try:
        from .config import Config
        cfg = Config()
        risk_cfg = cfg.risk if hasattr(cfg, 'risk') else {}
    except Exception:
        risk_cfg = {}

    # Секторный анализ
    sectors = risk_cfg.get('sectors', {})
    sector_counts = {}
    if positions and sectors:
        for sym in positions:
            for sector_name, sector_symbols in sectors.items():
                if sym in sector_symbols:
                    sector_counts[sector_name] = sector_counts.get(sector_name, 0) + 1
                    break

    # Сводка по позициям
    pos_values = positions.values() if positions else []
    long_count = sum(1 for p in pos_values if isinstance(p, dict) and p.get('side') == 'Buy')
    short_count = sum(1 for p in pos_values if isinstance(p, dict) and p.get('side') == 'Sell')
    total_margin = sum(
        float(p.get('margin', 0) or p.get('positionIM', 0))
        for p in pos_values
        if isinstance(p, dict)
    )

    return {
        'daily_pnl': get_daily_pnl(),
        'circuit_breaker': get_circuit_breaker_status(),
        'correlation': get_correlation_matrix(),
        'dynamic_max_positions': get_dynamic_max_positions(),
        'limits': {
            'max_daily_loss': risk_cfg.get('max_daily_loss', 50),
            'max_total_margin': risk_cfg.get('max_total_margin', 300),
            'max_position_size': risk_cfg.get('max_position_size', 100),
            'max_drawdown_pct': risk_cfg.get('max_drawdown_pct', 15),
            'max_long_positions': risk_cfg.get('max_long_positions', 12),
            'max_per_sector': risk_cfg.get('max_per_sector', 3),
            'banned_symbols': risk_cfg.get('banned_symbols', []),
        },
        'positions_summary': {
            'total_count': len(positions) if isinstance(positions, dict) else 0,
            'long_count': long_count,
            'short_count': short_count,
            'total_margin': round(total_margin, 2),
            'sector_counts': sector_counts,
        },
        'timestamp': datetime.now(UTC).isoformat(),
    }


# ═══════════════════════════════════════════════════════════════════════════
# BlackSwan v2 — корреляционная паника (v9, 01.08.2026)
# ═══════════════════════════════════════════════════════════════════════════

BLACKSWAN_MIN_RED_POSITIONS = 5   # мин. кол-во позиций в минусе для алерта
BLACKSWAN_TOTAL_UPNL_THRESHOLD = -150  # общий uPnL хуже этого → алерт (не закрытие!)

def check_correlation_panic(positions: dict) -> str | None:
    """BlackSwan v2: алерт (НЕ закрытие) при >=5 позициях в минусе И общем uPnL хуже порога.

    Порог задан константами BLACKSWAN_MIN_RED_POSITIONS (5) и
    BLACKSWAN_TOTAL_UPNL_THRESHOLD (-150). Вызывается каждый цикл из main_async,
    возвращает строку-причину для алерта; позиции не закрывает.
    """
    if not positions:
        return None
    
    red_count = 0
    total_upnl = 0.0
    red_symbols = []
    
    for sym, p in positions.items():
        upnl = float(p.get('unrealisedPnl', p.get('upnl', 0)))
        total_upnl += upnl
        if upnl < 0:
            red_count += 1
            red_symbols.append(f'{sym}(${upnl:.0f})')
    
    if red_count >= BLACKSWAN_MIN_RED_POSITIONS and total_upnl < BLACKSWAN_TOTAL_UPNL_THRESHOLD:
        reason = (
            f'BlackSwan: {red_count} позиций в минусе ({", ".join(red_symbols)}), '
            f'общий uPnL=${total_upnl:.0f} < ${BLACKSWAN_TOTAL_UPNL_THRESHOLD}'
        )
        return reason
    
    return None

# ═══════════════════════════════════════════════════════════════════════════
# Emergency Close / Kill Switch
# ═══════════════════════════════════════════════════════════════════════════

def emergency_close_all(reason: str, positions: dict | None = None) -> dict:
    """Закрыть ВСЕ позиции по рынку + отменить ВСЕ открытые ордера.
    Вызывается из RPC /emergency_close и /kill_switch.

    Args:
        reason: причина закрытия (для лога)
        positions: словарь позиций {symbol: {...}}. Если None — загрузит сам.

    Returns:
        {'closed': int, 'failed': int, 'orders_cancelled': int,
         'positions_left': int, 'orders_left': int, 'message': str}
    """
    from .alerts import add_alert, log_event
    from .api import bybit, cancel_all_orders, fetch_orders, fetch_positions

    # 1. Сначала снимаем ВСЕ открытые ордера — иначе они переживут закрытие
    orders_cancelled = 0
    try:
        ok, orders_cancelled = cancel_all_orders()
        if not ok:
            log_event('⚠️ kill switch: cancel-all вернул ошибку, продолжаю закрытие')
    except Exception as e:
        log_event(f'⚠️ kill switch: cancel-all exception: {e}')

    # 2. Закрываем позиции
    if positions is None:
        try:
            positions = fetch_positions()
        except Exception as e:
            return {'closed': 0, 'failed': 0, 'orders_cancelled': orders_cancelled,
                    'positions_left': -1, 'orders_left': -1,
                    'message': f'fetch_positions error: {e}'}

    if not positions:
        msg = f'No open positions, orders_cancelled={orders_cancelled}'
        log_event(f'🚨 EMERGENCY CLOSE: {reason} — {msg}')
        # Верифицируем, что ордера реально сняты
        time.sleep(1)
        try:
            ord_left = fetch_orders() or {}
            orders_left = len(ord_left)
        except Exception:
            orders_left = -1
        if orders_left > 0:
            add_alert('STOP',
                f'🚨 KILL SWITCH VERIFY: позиций нет, но остались ордера={orders_left} '
                f'(cancel-all сообщил {orders_cancelled}) — ПРОВЕРЬ РУКАМИ')
        return {'closed': 0, 'failed': 0, 'orders_cancelled': orders_cancelled,
                'positions_left': 0, 'orders_left': orders_left, 'message': msg}

    closed = 0
    failed = 0
    errors = []

    for sym, p in positions.items():
        if not isinstance(p, dict):
            continue
        size = float(p.get('size', 0) or 0)
        if size <= 0:
            continue
        side = p.get('side', 'Buy')
        idx = p.get('positionIdx', 0)
        close_side = 'Sell' if side == 'Buy' else 'Buy'

        try:
            order = bybit('POST', '/v5/order/create', {
                'category': 'linear',
                'symbol': sym,
                'side': close_side,
                'orderType': 'Market',
                'qty': str(size),
                'positionIdx': idx,
                'reduceOnly': True,
                'timeInForce': 'IOC',
            })
            if order and order.get('retCode') == 0:
                closed += 1
            else:
                failed += 1
                err = order.get('retMsg', '?') if order else 'no response'
                errors.append(f'{sym}: {err}')
        except Exception as e:
            failed += 1
            errors.append(f'{sym}: {e}')

    msg = f'CLOSED={closed} FAILED={failed}'
    if errors:
        msg += f' errors={errors[:3]}'

    # Логируем
    log_event(f'🚨 EMERGENCY CLOSE: {reason} — {msg}')

    # 3. Повторная проверка: позиции и ордера должны быть нулевыми
    time.sleep(1)  # даём бирже догнать
    try:
        pos_left = fetch_positions() or {}
        ord_left = fetch_orders() or {}
        positions_left = sum(1 for p in pos_left.values()
                             if isinstance(p, dict) and float(p.get('size', 0) or 0) > 0)
        orders_left = len(ord_left)
    except Exception as e:
        positions_left = -1
        orders_left = -1
        log_event(f'⚠️ kill switch: verify exception: {e}')

    # Эскалация если что-то осталось или были ошибки
    if failed > 0 or positions_left > 0 or orders_left > 0:
        add_alert('STOP',
            f'🚨 KILL SWITCH VERIFY FAILED: closed={closed} failed={failed} '
            f'positions_left={positions_left} orders_left={orders_left} '
            f'orders_cancelled={orders_cancelled} — ПРОВЕРЬ РУКАМИ')

    return {'closed': closed, 'failed': failed,
            'orders_cancelled': orders_cancelled,
            'positions_left': positions_left, 'orders_left': orders_left,
            'message': msg}
