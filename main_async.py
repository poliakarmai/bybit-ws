"""
main_async.py — Async главный цикл (Фаза 5.3 — asyncio-миграция).

Заменяет main.py: все I/O-запросы выполняются параллельно через asyncio.
Бизнес-логика (тяжёлые проверки) остаётся синхронной — вызывается через run_in_executor.
RPC-сервер — в отдельном потоке (как и раньше).

Безопасность:
- Запускается как ОТДЕЛЬНЫЙ сервис, не трогает main.py
- При ошибке async — fallback на синхронные вызовы
- Все тесты main.py продолжают работать
"""

import asyncio
import os
import signal
import threading
import time
import traceback
from datetime import datetime
from functools import partial
from pathlib import Path

# ── Пути ──
DATA_DIR = Path.home() / ".local" / "share" / "bybit-ws"
HEALTH_FILE = DATA_DIR / "health.txt"

# ── Импорты ──
from . import ORDERS_SNAPSHOT, POSITIONS_SNAPSHOT
from .alerts import add_alert, log_event, send_telegram_alert

# Async API
from .api import (
    fetch_orders_async,
    fetch_positions_and_orders,
    get_bb_data_async,
)
from .config import Config
from .push_notifier import send_critical_alert, send_high_alert
from .snapshot import save_json

# Async DB
from .state_db import StateDB, adb

sync_db = StateDB()

# Синхронные модули (вызываются через executor)
from . import protections
from .auto_entry import auto_entry_scan
from .auto_short import (
    check_auto_short,
    check_junk_dca,
    check_short_time_sl,
    should_disable_short,
)
from .auto_tp import apply_auto_tp, auto_take_profit
from .bb_scalp import check_scalp_signals, execute_scalp
from .cleanup import cancel_expired_bot_orders, report_expired_orders
from .correlation import check_correlation
from .dca import check_dca
from .flat_alarms import check_flat_alarms
from .funding_entry import check_funding_signals, execute_funding_entry
from .funding_rotation import check_funding_rotation
from .margin_alerts import check_margin_utilization
from .mean_revert import check_mean_revert, execute_mean_revert
from .metrics import ensure_today, record_alert
from .overbought import check_overbought_async, rotate_watchlist
from .partial_tp import check_partial_tp
from .pump_detect import check_pumps, check_weekly_pumps
from .reporting import check_profit_triggers, send_summary, should_send_summary
from .risk_manager import check as risk_check
from .risk_manager import is_circuit_breaker_active
from .sl_reentry import check_sl_reentry
from .unified_sl import manage_sl

# ── Константы ──
SHUTDOWN = False
SHUTDOWN_EVENT: asyncio.Event | None = None
_shutdown_logged = False
MEAN_REVERT_ENABLED = False  # отключено 01.08.2026 — BB%=0-5% на падающем рынке не работает


def request_shutdown() -> None:
    """Единая точка: выставить флаг, разбудить ожидание, залогировать один раз."""
    global SHUTDOWN, _shutdown_logged
    SHUTDOWN = True
    if SHUTDOWN_EVENT is not None:
        SHUTDOWN_EVENT.set()
    if not _shutdown_logged:
        _shutdown_logged = True
        log_event('SIGTERM received, shutting down...')


def is_shutdown() -> bool:
    """Живое чтение флага для других модулей.

    `from .main_async import SHUTDOWN` в чужой функции делает СНИМОК значения на
    входе в вызов — проверки внутри длинной функции так не срабатывают никогда.
    Импортировать надо эту функцию и звать её в точке проверки.
    """
    return SHUTDOWN


async def _interruptible_sleep(seconds: float) -> bool:
    """Спит до seconds, но просыпается сразу по SIGTERM. True = разбудили шатдауном."""
    if SHUTDOWN_EVENT is None:              # до инициализации цикла — обычный сон
        await asyncio.sleep(seconds)
        return SHUTDOWN
    try:
        await asyncio.wait_for(SHUTDOWN_EVENT.wait(), timeout=seconds)
        return True
    except TimeoutError:
        return False


# ═══════════════════════════════════════════════════════════
# Async helpers
# ═══════════════════════════════════════════════════════════
def _sync_manual_marks(positions):
    """Позиция, открытая в приложении, сама получает ручную метку.

    Иначе auto_sl/auto_tp считают её своей: двигают SL, ставят TP, закрывают по
    профиту. Метка из /enter у таких входов не появляется — её физически некому
    поставить, знает только биржа (createType=CreateByUser).
    """
    from .alerts import log_event
    from .manual_positions import entry_origin, is_manual_position, mark_manual_position
    for sym, p in (positions or {}).items():
        if is_manual_position(sym):
            continue
        origin, link = entry_origin(sym, int(p.get('openTime') or 0) or None)
        # Только пустой link — гарантированно приложение (CreateByUser, не наш код).
        # 'h…' до 31.10 мог поставить и /enter, и авто-модуль без префикса —
        # такие не метим, чтобы не отобрать у бота управление его же позицией.
        if origin != 'manual' or link:
            continue
        mark_manual_position(sym, entry=p.get('entry'), side=p.get('side'),
                             leverage=p.get('leverage'), note='вход из приложения (link пуст)')
        log_event(f'🖐 {sym} помечена ручной: ордер открыт из приложения (link пуст)')


def _clean_pump_state(data_dir, positions, db=None):
    """Sync helper: pump_state + pumps.json cleanup (через StateDB, под его RLock).

    db — инъекция для тестов: без неё функция всегда бьёт в ПРОДОВУЮ базу,
    и прогон теста вычищает живой pump_state (инцидент 25.10).
    """
    from .alerts import log_event
    # Фаза 11 C2: раньше здесь был прямой sqlite3.connect в обход StateDB._lock —
    # гонка с StateDB на WAL. Теперь только через StateDB и его блокировку.
    db = db if db is not None else sync_db
    with db._lock:
        pump_syms = [r[0] for r in db.conn.execute("SELECT symbol FROM pump_state").fetchall()]
        orphaned = [s for s in pump_syms if s not in (positions or {})]
        for sym in orphaned:
            db.conn.execute("DELETE FROM pump_state WHERE symbol=?", (sym,))
            db.conn.commit()
            log_event(f'🧹 pump_state clean: {sym} (позиция закрыта)')
    
    import json as _json
    pump_file = data_dir / 'pumps.json'
    if pump_file.exists():
        pumps = _json.loads(pump_file.read_text())
        stale, changed, now = [], False, time.time()
        for s in list(pumps):
            e = pumps.get(s) or {}
            if s in (positions or {}):
                if e.pop('closed_at', None):
                    changed = True  # пара снова в игре (авто-вход) — старая метка не нужна
                continue
            if e.get('manual'):
                # Ручную метку не выбрасываем сразу: импорт закрытия идёт ПОСЛЕ
                # очистки в том же цикле и спрашивает is_manual_position(include_closed).
                # ponytail: держим 48ч на символ; если ручные сделки на одном тикере
                # пойдут чаще, нужна привязка метки к orderId.
                if not e.get('closed_at'):
                    e['closed_at'] = now
                    changed = True
                elif now - float(e['closed_at']) > 48 * 3600:
                    stale.append(s)
            else:
                stale.append(s)
        for s in stale:
            del pumps[s]
        if stale or changed:
            pump_file.write_text(_json.dumps(pumps, indent=2))
            log_event(f'🧹 pumps.json clean: удалено {len(stale)}, метки закрытия обновлены {changed}')


SLTP_MATCH_TOL = 0.003  # 0.3%: цена выхода считается «на уровне» нашего SL/TP

# Биржа сама говорит, когда позицию закрыл не рынок, а ликвидатор:
# BustTrade — принудительное закрытие по марже (кросс: убыток может превышать
# залог позиции), Liquidation/PartialLiquidation — то же в разных версиях API,
# AdlTrade — авто-делеверидж (не наша ликвидация, но и не рыночный выход).
LIQ_EXEC_TYPES = {'BustTrade', 'Liquidation', 'PartialLiquidation'}
ADL_EXEC_TYPES = {'AdlTrade'}


def classify_exit(exit_price, sl, tp, hold_hours, tol=SLTP_MATCH_TOL, exec_type=None):
    """Механизм выхода по цене против выставленных нами SL/TP.

    Знак PnL НЕ используется: он давал «TP» на убытке (частичные закрытия, DCA)
    и кормил этим self-learn. Нет уровней — честный 'Unknown'.
    """
    def _at(level):
        try:
            return bool(level) and abs(float(exit_price) - float(level)) / float(level) <= tol
        except (TypeError, ValueError, ZeroDivisionError):
            return False

    # execType главнее цены: ликвидация случается и без касания нашего SL
    # (кросс-маржа, гэп), и наоборот — цена у SL при BustTrade уже не наша заслуга.
    if str(exec_type or '') in LIQ_EXEC_TYPES:
        return 'LIQ'
    if str(exec_type or '') in ADL_EXEC_TYPES:
        return 'ADL'
    if _at(tp):
        return 'TP'
    if _at(sl):
        return 'SL'
    # Порог — от TIME_EXIT_HOURS: при 48ч ветка была недостижима навсегда, и все
    # закрытия time-exit ложились 'NO_MATCH'. Запас 10% на задержку тика/записи.
    if hold_hours is not None:
        from .time_exit import TIME_EXIT_HOURS
        if hold_hours > TIME_EXIT_HOURS * 0.9:
            return 'Time'
    # Один 'Unknown' смешивал два разных случая и прятал диагностику
    # (12.11: 18 сделок/−$219 за 30д, разобрать нельзя).
    if not (sl or tp):
        return 'NO_LEVELS'
    return 'NO_MATCH'


def _tagged_exit_reason(sym, entry_side, closed_ts):
    """Причина выхода из тега time_exit (свежий, ≤3600с) или None.

    Тег пишет apply_time_exits ДО ордера: по цене закрытия time-exit не отличить
    от 'NO_MATCH', а hold из closed-pnl бывает мусорным (createdTime ≈ updatedTime).
    Тег читается с удалением (pop) — в том числе устаревший, чтобы не всплыл позже.
    """
    tag = sync_db.pop_kv(f'exit_tag:{sym}:{entry_side}')
    if not isinstance(tag, dict):
        return None
    try:
        fresh = int(closed_ts) - int(tag.get('ts') or 0) <= 3600
    except (TypeError, ValueError):
        return None
    return tag.get('reason') if fresh else None


def _import_bybit_trades(data_dir):
    """Sync helper: import closed trades from Bybit API + dedup + canary tracking."""
    import json as _json

    from .alerts import log_event
    from .api import bybit
    from .journal.self_learn import (
        match_canary_entry as _match_canary,
    )
    from .journal.self_learn import (
        record_canary_result as _record_canary,
    )
    from .journal.self_learn import (
        record_exit as _record_exit,  # NEW v4
    )
    from .journal.self_learn import (
        record_trade_result as _record_streak,  # NEW v4
    )
    trades_file = data_dir / 'trades.jsonl'
    existing_keys = set()
    if trades_file.exists():
        with open(trades_file) as _f:
            for _line in _f:
                _line = _line.strip()
                if _line:
                    try:
                        _d = _json.loads(_line)
                        existing_keys.add((_d.get('symbol',''), _d.get('ts',0), _d.get('side','')))
                    except Exception as e:
                        log_event(f'⚠️ main_async: trades.jsonl line parse (dedup key): {type(e).__name__}: {e}')
    hist = bybit('GET', '/v5/position/closed-pnl?category=linear&limit=100')
    imported = 0
    if hist and hist.get('retCode') == 0:
        with open(trades_file, 'a') as _f:
            for item in hist['result'].get('list', []):
                sym = item.get('symbol', '')
                side = 'sell' if item.get('side') == 'Sell' else 'buy'
                qty = float(item.get('qty', 0))
                price = float(item.get('avgExitPrice', item.get('avgEntryPrice', 0)))
                ts_val = int(item.get('updatedTime', 0)) / 1000
                pnl = float(item.get('closedPnl', 0))
                fees = float(item.get('openFee') or 0) + float(item.get('closeFee') or 0)
                try:
                    lev = int(float(item.get('leverage') or 0)) or None
                except (TypeError, ValueError):
                    lev = None
                ext_id = str(item.get('orderId') or '') or None
                key = (sym, ts_val, side)
                if key not in existing_keys and qty > 0:
                    _f.write(_json.dumps({
                        'symbol': sym, 'side': side, 'qty': qty,
                        'price': price, 'ts': ts_val, 'fee': fees, 'source': 'bybit_history',
                        'pnl': pnl, 'external_id': ext_id,
                    }) + '\n')
                    imported += 1
                    existing_keys.add(key)
                    # ── SQLite: запись в trade_history для self-learn ──
                    entry_ts_raw = int(item.get('createdTime') or 0)
                    upd_ts_raw = int(item.get('updatedTime') or 0)
                    # closed-pnl и trade_history живут стороной ЗАКРЫТИЯ (Sell закрывает
                    # LONG), а диагностика входа и SL/TP — стороной ВХОДА.
                    closing_side = 'Buy' if side == 'buy' else 'Sell'
                    entry_side = 'Sell' if closing_side == 'Buy' else 'Buy'
                    # ── Время входа (31.12.2026) ──────────────────────────────
                    # Bybit пишет createdTime = момент СОЗДАНИЯ записи closed-pnl,
                    # а не момент входа: у максимум-холдинговых закрытий он равен
                    # updatedTime (разница — миллисекунды). Тогда и hold_hours
                    # мусорный (≈1e-06), и окно атрибуции ищет ордер входа не там
                    # → strategy='unknown'. Достоверный вход у нас уже записан
                    # строкой record_entry по факту филла — берём его оттуда.
                    open_row = None
                    try:
                        open_row = sync_db.find_open_trade(
                            sym, entry_side, float(item.get('avgEntryPrice') or 0) or None)
                    except Exception as e:
                        log_event(f'⚠️ main_async: find_open_trade {sym}: {type(e).__name__}: {e}')
                    garbage_entry_ts = bool(entry_ts_raw) and abs(upd_ts_raw - entry_ts_raw) < 120_000
                    entry_ts_reliable = not garbage_entry_ts
                    if open_row and (garbage_entry_ts or not entry_ts_raw):
                        row_entry_at = int(open_row.get('entry_at') or 0)
                        if row_entry_at > 0:
                            entry_ts_raw = row_entry_at * 1000
                            entry_ts_reliable = True
                    hold_h = (ts_val - entry_ts_raw/1000) / 3600 if entry_ts_raw else None
                    if not entry_ts_reliable or (hold_h is not None and hold_h <= 0):
                        # Время входа неизвестно (closed-pnl отдал мусор, а своей
                        # строки нет) — честнее NULL, чем 5e-07 «часа».
                        hold_h = None
                    # Bybit отдаёт stopLoss/takeProfit=null → механизм выхода берём
                    # из SL/TP, которые мы держали у позиции, а не из знака PnL.
                    sltp = sync_db.get_position_sltp(
                        sym, entry_side,
                        entry_price=float(item.get('avgEntryPrice') or 0) or None) or {}
                    exit_reason = _tagged_exit_reason(sym, entry_side, ts_val)
                    if exit_reason is None:
                        exit_reason = classify_exit(price, sltp.get('sl'), sltp.get('tp'), hold_h,
                                                    exec_type=item.get('execType'))
                    # Раньше эти закрытия молча падали в 'Unknown' и всплывали
                    # только при разборе PnL. Теперь причина видна в SSOT-логе.
                    if exit_reason in ('NO_LEVELS', 'NO_MATCH'):
                        log_event(f'❔ выход {exit_reason} {sym}: exit={price} '
                                  f'sl={sltp.get("sl")} tp={sltp.get("tp")} hold={hold_h}')
                    try:
                        diag = sync_db.get_entry_diagnostic_for_close(sym, closing_side) or {}
                        # Атрибуция механизма входа: orderLinkId ордера, которым
                        # открыта позиция (уже запрашивается для _manual).
                        # Фолбэк 'unknown' — честнее, чем ярлык 'auto' для всех.
                        _link = None
                        _strategy = 'unknown'
                        try:
                            from .manual_positions import (
                                entry_origin,
                                is_manual_position,
                                strategy_by_link,
                            )
                            _manual = 1 if is_manual_position(sym, include_closed=True) else 0
                            # Ордер входа решает: если он без нашего префикса —
                            # вход ручной, чья бы метка ни лежала в pumps.json.
                            _origin, _link = entry_origin(sym, int(entry_ts_raw) or None)
                            _strategy = strategy_by_link(_link)
                            if _origin == 'auto':
                                _manual = 0
                            elif _origin == 'manual':
                                _manual = 1
                        except Exception:
                            _manual = 0
                        # Атрибуция: префикс ордера входа точнее, чем имя, записанное
                        # при постановке лимитки. Если префикс не распознан, но наша
                        # открытая строка есть — берём стратегию оттуда.
                        if _strategy == 'unknown' and open_row:
                            _strategy = (open_row.get('strategy') or 'unknown')
                        # Полное закрытие уже открытой у нас строки → UPDATE, а не
                        # вставка дубля (фантомные open-строки, 31.12.2026).
                        # Частичное закрытие (qty меньше размера входа) оставляем
                        # отдельной строкой: остаток позиции ещё жив.
                        _same_qty = False
                        if open_row:
                            try:
                                _open_size = float(open_row.get('size') or 0)
                                _same_qty = (_open_size > 0
                                             and abs(_open_size - qty) / _open_size <= 0.05)
                            except (TypeError, ValueError):
                                _same_qty = False
                        if open_row and _same_qty:
                            sync_db.close_open_trade(
                                int(open_row['id']),
                                exit_price=price, pnl=pnl, size=qty, fees=fees,
                                exit_reason=exit_reason, hold_hours=hold_h,
                                closed_at=int(ts_val), external_id=ext_id,
                                leverage=lev, manual=_manual, strategy=_strategy,
                            )
                            log_event(f'🧩 trade_history: закрыл открытую строку '
                                      f'#{open_row["id"]} {sym} (без дубля)')
                        else:
                            sync_db.add_trade(
                                symbol=sym, side=closing_side,
                                strategy=_strategy, entry_price=float(item.get('avgEntryPrice', 0)),
                                exit_price=price, size=qty, pnl=pnl,
                                entry_at=int(entry_ts_raw / 1000) if entry_ts_raw else None,
                                closed_at=int(ts_val),
                                exit_reason=exit_reason, hold_hours=hold_h,
                                bb_pct=diag.get('bb_pct'), rsi=diag.get('rsi'),
                                entry_reason=diag.get('entry_reason'),
                                # Снимок входа (01.11.2026): состояние рынка в момент входа,
                                # а не в момент закрытия — иначе анализ «почему минус» врёт.
                                score=diag.get('score'), regime=diag.get('regime'),
                                funding=diag.get('funding'), confluence=diag.get('confluence'),
                                manual=_manual,
                                fees=fees, leverage=lev, external_id=ext_id,
                            )
                        # ── Метрики: TP/SL за день. Единый фаннел всех закрытий
                        # (async-движок), иначе metrics.json не пополняется —
                        # record_alert() вызывался только из легаси main.py.
                        if exit_reason in ('TP', 'SL'):
                            record_alert(exit_reason, symbol=sym)
                        if exit_reason in ('LIQ', 'ADL'):
                            # Ликвидация не должна проходить молча: 30.10 она ушла
                            # в базу как 'Unknown' и всплыла только при разборе PnL.
                            log_event(f'💀 {exit_reason} {sym}: PnL ${pnl:.2f} '
                                      f'(плечо {lev}x, {qty} шт, execType={item.get("execType")})')
                            try:
                                from .alerts import send_telegram_alert as _tg
                                _tg(f'💀 {exit_reason} {sym} ({closing_side}): ${pnl:.2f} '
                                    f'при {lev}x, {qty} шт', level='STOP')
                            except Exception as e:
                                log_event(f'⚠️ main_async: STOP telegram alert: {type(e).__name__}: {e}')
                    except Exception as e:
                        log_event(f'⚠️ trade_history insert failed for {sym}: {e}')
                    # ── v4: Exit reason tracking + streak ──
                    # Время входа: если closed-pnl отдал мусор (createdTime≈updatedTime),
                    # выше уже подставили entry_at нашей открытой строки.
                    entry_ts = entry_ts_raw / 1000 if entry_ts_raw else 0
                    try:
                        hold_h = (ts_val - entry_ts) / 3600 if entry_ts > 0 else None
                        if hold_h is not None and hold_h <= 0:
                            hold_h = None  # нет валидного entry_ts — не выдаём 0 за длительность
                        # exit_reason посчитан выше из SL/TP позиции (не из знака PnL).
                        # Ручные входы владельца в обучение не идут: они кормят WR,
                        # streak-cooldown, bandit-posterior и exit_stats (замер 26.10:
                        # manual = -$410 из -$441 общего минуса). Журнал и аналитика
                        # (trade_history) их по-прежнему видят.
                        if not _manual:
                            _record_exit(sym, side, pnl, exit_reason, hold_h or 0,
                                         float(item.get('avgEntryPrice', 0)),
                                         float(item.get('avgExitPrice', 0)))
                            _record_streak(pnl)
                            # ── V9: micro-updates after each trade ──
                            if hold_h is None:
                                log_event(f'⏭ self-learn: {sym} без валидного hold — micro-update пропущен')
                            else:
                                try:
                                    from .journal.self_learn import (
                                        on_trade_closed as _micro_update,
                                    )
                                    _micro_update(sym, side, pnl, hold_h, exit_reason)
                                except Exception as e:
                                    log_event(f'⚠️ self-learn micro-update failed for {sym}: {e}')
                    except Exception as e:
                        log_event(f'⚠️ self-learn exit/streak failed for {sym}: {e}')
                    # Проброс в canary-трекер: только для канареечных входов
                    try:
                        if entry_ts > 0 and _match_canary(sym, side, ts_val, window=int(ts_val - entry_ts) + 3600):
                            _record_canary(pnl > 0)
                    except Exception as e:
                        log_event(f'⚠️ canary tracking failed for {sym}: {e}')
    log_event(f'📥 Импорт истории Bybit: {imported} новых трейдов (всего {len(existing_keys)})')
    return imported


def _load_trades_for_journal(data_dir):
    """Sync helper: load trades.jsonl for journal + self-learning."""
    import json as _json
    trades_file = data_dir / 'trades.jsonl'
    trades = []
    if trades_file.exists():
        with open(trades_file) as _f:
            for _line in _f:
                _line = _line.strip()
                if _line:
                    trades.append(_json.loads(_line))
    return trades



def _log_late_result(name: str, fut) -> None:
    """Поток после таймаута жив — его результат нельзя выбрасывать молча."""
    try:
        res = fut.result()
        log_event(f'⏱ {name}: поздний результат после таймаута — {str(res)[:200]}')
    except Exception as e:
        log_event(f'⏱ {name}: поздний сбой после таймаута — {e}')


async def run_in_thread(fn, *args, timeout=25):
    """Выполнить синхронную функцию в потоке с таймаутом.

    asyncio.wait, а не wait_for: wait_for отменяет future, поток продолжает
    работу и его результат теряется (ордер может встать уже «в никуда»).
    Здесь таймаут только отпускает цикл, а поздний результат логируется.
    """
    fn_name = fn.__name__ if hasattr(fn, '__name__') else 'unknown'
    try:
        loop = asyncio.get_event_loop()
        fut = loop.run_in_executor(None, partial(fn, *args))
        done, _ = await asyncio.wait({fut}, timeout=timeout)
        if not done:
            log_event(f'⚠️ TIMEOUT {fn_name} after {timeout}s — поток жив, ждём поздний результат')
            fut.add_done_callback(partial(_log_late_result, fn_name))
            return [], fn_name
        return fut.result(), None
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        log_event(f'💥 run_in_thread({fn_name}) unhandled: {e}')
        log_event(f'   traceback: {tb[:500]}')
        return [], str(e)


_ORDERS_CACHE: dict = {}  # последний успешный снимок ордеров (WS-ветка: fallback при ошибке REST)
_PENDING_ENTRIES: dict = {}  # symbol -> {side, ts}: вход повис по таймауту, ждёт сверки


_ENTRY_SCAN_BUSY = False


def _auto_entry_single_flight(positions: dict):
    """auto_entry_scan с защитой от наложения сканов.

    run_in_thread отпускает цикл по таймауту, а поток живёт дальше; следующий
    цикл запустил бы второй скан параллельно первому → двойной вход по одному
    сигналу. Флаг ставится и снимается ВНУТРИ потока, поэтому переживает таймаут.
    """
    global _ENTRY_SCAN_BUSY
    if _ENTRY_SCAN_BUSY:
        log_event('⏭ ENTRY auto_entry: прошлый скан ещё идёт — пропускаю цикл')
        return []
    _ENTRY_SCAN_BUSY = True
    try:
        return auto_entry_scan(positions)
    finally:
        _ENTRY_SCAN_BUSY = False


def _note_entry(positions: dict, sym: str, side: str) -> None:
    """Учесть только что открытый вход в локальном снапшоте.

    risk_check следующего источника в том же цикле получает снапшот, взятый ДО
    входа: без этого 3 входа в коррелированные символы за цикл проходят лимиты.
    size=0 — чтобы manage_sl/auto_tp не приняли заглушку за реальную позицию.
    """
    if sym and isinstance(positions, dict):
        positions.setdefault(sym, {'symbol': sym, 'side': side or 'Buy',
                                   'size': 0, 'entry': 0, 'mark': 0})


def _entries_paused() -> bool:
    """Пауза RPC: блокирует ВСЕ источники входов (не только auto_short/DCA)."""
    from .rpc import rpc_state
    return bool(rpc_state.get("paused"))


PENDING_TTL = 300  # сек: сколько ждём подтверждения «позднего» входа


def _pending_reconcile(positions: dict) -> None:
    """Сверить входы, повисшие по таймауту, с реальным снапшотом.

    run_in_thread не может убить поток: после таймаута execute_* может ещё
    поставить ордер, а результат уже выброшен. Такой символ помечается pending
    (новые входы по нему блокируются), и следующий снапшот показывает правду.
    """
    for sym, info in list(_PENDING_ENTRIES.items()):
        pos = (positions or {}).get(sym) or {}
        if float(pos.get('size') or 0) > 0:
            log_event(f'⏱ Поздний вход подтверждён: {sym} {info.get("side")} — позиция в снапшоте')
            record_alert('ENTRY_LATE', symbol=sym)
            _PENDING_ENTRIES.pop(sym, None)
        elif time.time() - info.get('ts', 0) > PENDING_TTL:
            log_event(f'⏱ Поздний вход {sym} {info.get("side")}: позиции нет {PENDING_TTL}с — ордер не встал')
            _PENDING_ENTRIES.pop(sym, None)


async def _maybe_execute(fn, entry_info, label=''):
    """Единая точка исполнения входов: пауза блокирует любой источник.

    Раньше paused проверялся только у auto_short/DCA (main_async.py:400,546),
    а funding/scalp/mean_revert/auto_entry входили на паузе.
    """
    if _entries_paused():
        log_event(f'⏸ ENTRY {label or fn.__name__} пропущен: пауза')
        return False, 'paused'

    sym = entry_info.get('symbol') if isinstance(entry_info, dict) else None
    if sym and sym in _PENDING_ENTRIES:
        log_event(f'⏳ ENTRY {label or fn.__name__}: {sym} ждёт сверки прошлого таймаута')
        return False, 'pending_verify'

    res, err = await run_in_thread(fn, entry_info)
    if sym and err == getattr(fn, '__name__', None):
        # timeout внутри run_in_thread: поток жив, ордер может встать
        _PENDING_ENTRIES[sym] = {'side': entry_info.get('side'), 'ts': time.time()}
        log_event(f'⏱ ENTRY {label or fn.__name__}: таймаут, {sym} → pending (сверка по снапшоту)')
    return res, err


async def fetch_all_bb_parallel(symbols, interval='D'):
    """Параллельная загрузка BB для всех символов."""
    if not symbols:
        return {}
    tasks = [get_bb_data_async(s, interval) for s in symbols]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    return {
        s: r for s, r in zip(symbols, results)
        if r and not isinstance(r, Exception)
    }


async def async_positions_snapshot():
    """Параллельная загрузка позиций + ордеров (REST)."""
    try:
        positions, orders = await fetch_positions_and_orders()
    except Exception as e:
        log_event(f'⚠️ async fetch_positions error: {e}')
        return {}, {}

    # Сохраняем снепшоты ВСЕГДА, включая пустой dict: «позиций нет» — тоже факт.
    # Гвард `if positions:` оставлял закрытые позиции в state.db навсегда, и
    # /positions показывал фантомы (10.11: GRAM/LTC после закрытия, 0 на бирже).
    await asyncio.get_event_loop().run_in_executor(
        None, save_json, POSITIONS_SNAPSHOT, positions
    )
    await asyncio.get_event_loop().run_in_executor(
        None, sync_db.save_positions, positions
    )
    await asyncio.get_event_loop().run_in_executor(
        None, save_json, ORDERS_SNAPSHOT, orders
    )

    return positions, orders


async def async_positions_snapshot_ws(last_rest_sync: float, rest_interval: float):
    """
    Гибридная загрузка позиций (Фаза 6.3):
    - Если BYBIT_WS_FULL_ENABLED=1 и приватный WS жив: позиции из WS-кеша
    - REST-сверка раз в rest_interval секунд для коррекции
    - При падении WS: fallback на REST
    Возвращает (positions, orders, new_last_rest_sync).
    """
    from .ws_client import (
        get_all_positions,
        is_full_enabled,
        is_private_connected,
        is_private_stale,
    )

    if is_full_enabled() and is_private_connected() and not is_private_stale(120):
        # WS-режим: позиции из кеша
        positions = get_all_positions()
        # WS даёт позиции, но не ордера: пустой orders → auto_take_profit ставит дубли TP.
        # При ошибке REST берём последний известный снимок (пустота хуже: дубли TP необратимы).
        try:
            orders = await fetch_orders_async() or {}
            _ORDERS_CACHE.clear()
            _ORDERS_CACHE.update(orders)
        except Exception as e:
            orders = dict(_ORDERS_CACHE)
            log_event(f'⚠️ WS orders fetch error: {e} — используем последний снимок ({len(orders)})')

        # REST-сверка раз в REST_SYNC_INTERVAL
        now = time.time()
        new_last_rest_sync = last_rest_sync
        if now - last_rest_sync > rest_interval:
            try:
                rest_positions, rest_orders = await fetch_positions_and_orders()
                # Пустой dict — валидный ответ «позиций нет»: снимок и state.db
                # обновляем всегда, иначе закрытая позиция живёт в БД вечно.
                await asyncio.get_event_loop().run_in_executor(
                    None, save_json, POSITIONS_SNAPSHOT, rest_positions
                )
                await asyncio.get_event_loop().run_in_executor(
                    None, sync_db.save_positions, rest_positions
                )
                # Сверяем: если REST отличается → логируем, но используем REST
                ws_keys = set(positions.keys())
                rest_keys = set(rest_positions.keys())
                if ws_keys != rest_keys:
                    log_event(f'🔄 WS/REST desync: WS={ws_keys} REST={rest_keys}')
                    positions = rest_positions
                orders = rest_orders if rest_orders else orders
                if rest_orders:
                    _ORDERS_CACHE.clear()
                    _ORDERS_CACHE.update(rest_orders)
                new_last_rest_sync = now
            except Exception as e:
                log_event(f'⚠️ WS REST sync error: {e}')

        return positions, orders, new_last_rest_sync

    # Fallback: чистый REST
    positions, orders = await async_positions_snapshot()
    return positions, orders, last_rest_sync


# ═══════════════════════════════════════════════════════════
# Тяжёлый цикл (sync → async wrapper)
# ═══════════════════════════════════════════════════════════

async def heavy_cycle_async(cfg, positions, cycle_count, orders=None):
    """Async-обёртка над синхронным тяжёлым циклом."""
    HEAVY_CYCLE = cfg.monitor.heavy_cycle
    if cycle_count % HEAVY_CYCLE != 0:
        return

    t0 = time.time()
    log_event(f'⚡ heavy cycle #{cycle_count} start')

    # Параллельный запуск CPU-bound проверок
    tasks = []

    # Режим рынка
    from .regime import check_regime
    try:
        tasks.append(run_in_thread(check_regime))
    except TypeError:
        tasks.append(run_in_thread(check_regime, force=True))  # fallback

    # ── Фаза 5.4: авто-переключение LONG/SHORT по режиму (BYBIT_REGIME_AUTO=1) ──
    regime_auto = os.environ.get('BYBIT_REGIME_AUTO', '0') == '1'
    if regime_auto:
        try:
            from .lstm_regime import get_current_regime_strategy
            reg_strat = get_current_regime_strategy()
            import bybit_ws
            bybit_ws.REGIME_LONG_ENABLED = reg_strat['LONG_ENABLED']
            bybit_ws.REGIME_SHORT_ENABLED = reg_strat['SHORT_ENABLED']
            if cycle_count % 10 == 0:  # логируем раз в 10 тяжёлых циклов
                long_icon = 'OK' if reg_strat['LONG_ENABLED'] else 'OFF'
                short_icon = 'OK' if reg_strat['SHORT_ENABLED'] else 'OFF'
                log_event(
                    f'REGIME_AUTO: regime={reg_strat["regime"]} conf={reg_strat["confidence"]}% '
                    f'LONG={long_icon} SHORT={short_icon}'
                )
        except Exception as e:
            log_event(f'REGIME_AUTO error: {e}')

    # Авто-шорты (если не на паузе)
    from .rpc import rpc_state
    if not rpc_state.get("paused"):
        if should_disable_short():
            log_event('🚫 SHORT-входы отключены: PF < 1.0 на последних 30 сделках')
        else:
            tasks.append(run_in_thread(check_auto_short, positions or {}, timeout=90))
        tasks.append(run_in_thread(check_short_time_sl, positions or {}))  # Фаза 9
        tasks.append(run_in_thread(check_junk_dca, positions or {}, timeout=25))  # Фаза 11 A1: hard SL/max_loss/time_sl/max_hold

    # Корреляции
    tasks.append(run_in_thread(check_correlation, positions))

    # Перекупленность — ВНЕ gate `if positions:` (п5, 06.12.2026): при 0
    # perp-позициях (шлак в coins) SHORT-алерты молчали с 2 дек, хотя монеты
    # перегреты (ANT 95%, STRK 128% — прямой прогон). Сканеру positions не нужны:
    # фильтр `sym in positions` работает и с {}.
    ob_future = asyncio.ensure_future(check_overbought_async(positions or {}))

    # Пампы, перекупленность, funding — параллельно (независимые API-вызовы)
    if positions:
        # ── Авто-очистка pump_state для закрытых позиций ──
        # TASK H: строго ДО задач, которые могут открыть позицию (check_pumps /
        # check_weekly_pumps ниже). Иначе только что открытый символ отсутствует в
        # снапшоте `positions`, взятом в начале цикла, помечается «позиция закрыта»
        # и его состояние стирается → следующий цикл входит повторно.
        # Замер 18.10 по исполнениям QUSDT: вход 18:26:40 (Sell 130) → clean в
        # 18:26:41 → повторный вход 18:31:41 (Sell 130) → позиция 260 вместо 130,
        # причём шорт «БЕЗ SL». Тот же дубль: 17:46:38 (Sell 150) → 17:51:38 (Sell 140).
        try:
            await run_in_thread(_clean_pump_state, DATA_DIR, positions)
            await run_in_thread(_sync_manual_marks, positions)
        except Exception as e:
            log_event(f'⚠️ pump_state clean error: {e}')

        # Запускаем все независимые проверки параллельно (timeout 10s вместо 25s)
        pump_tasks = [
            run_in_thread(check_pumps, positions, timeout=10),
            run_in_thread(check_weekly_pumps, timeout=10),
            run_in_thread(check_funding_signals, positions, timeout=40),
            run_in_thread(check_funding_rotation, positions, timeout=40),
        ]
        pump_results = await asyncio.gather(*pump_tasks, return_exceptions=True)

        # Разбираем результаты (overbought поднят из гейта — см. ob_future выше)
        pump_result = pump_results[0]
        if not isinstance(pump_result, Exception) and pump_result:
            pump_msgs, _ = pump_result if isinstance(pump_result, tuple) else (pump_result, None)
            if isinstance(pump_msgs, list):
                for msg in pump_msgs:
                    add_alert('STOP', msg)
                    send_critical_alert(msg)  # Push: 🚨 на телефон

        weekly_result = pump_results[1]
        if not isinstance(weekly_result, Exception) and weekly_result:
            weekly_msgs, _ = weekly_result if isinstance(weekly_result, tuple) else (weekly_result, None)
            if isinstance(weekly_msgs, list):
                for msg in weekly_msgs:
                    add_alert('STOP', msg)
                    send_critical_alert(msg)  # Push: 🚨 на телефон

        # ── Funding Rate Momentum x10 ──
        funding_result = pump_results[2]
        if not isinstance(funding_result, Exception) and funding_result:
            try:
                fund_alerts, fund_entries = funding_result[0] if isinstance(funding_result[0], tuple) else (funding_result[0] or [], [])
                for msg in (fund_alerts or []):
                    add_alert('ENTRY', msg)
                for entry_info in (fund_entries or []):
                    try:
                        sym = entry_info['symbol']
                        side = entry_info['side']
                        entry_allowed, risk_reason = risk_check(positions or {}, new_symbol=sym, new_side=side)
                        if not entry_allowed:
                            log_event(f'🛑 Risk blocked funding {sym}: {risk_reason}')
                            continue
                        exec_result = await _maybe_execute(execute_funding_entry, entry_info, 'funding')
                        ok = exec_result[0] if isinstance(exec_result, tuple) else exec_result
                        if ok:
                            log_event(f'💰 Funding Entry: {entry_info}')
                            record_alert('ENTRY', symbol=sym)
                            _note_entry(positions, sym, side)
                    except Exception as e:
                        log_event(f'⚠️ funding execute error: {e}')
            except Exception as e:
                log_event(f'⚠️ funding_entry error: {e}\\n' + traceback.format_exc())

        # ── Funding Rotation (информационные алерты) ──
        # check_funding_rotation работает как ДЕТЕКТОР: только алерты, без авто-
        # исполнения. execute_rotation вызывающих не имеет и не подключается здесь.
        rot_result = pump_results[3]
        if not isinstance(rot_result, Exception) and rot_result:
            try:
                rotations = rot_result[0] if isinstance(rot_result[0], list) else (rot_result[0] or [])
                for r in (rotations or []):
                    add_alert('INFO', '🔄 Funding Rotation: ' + str(r.get('from', '?')) + ' → ' + str(r.get('to', '?')) + ' (' + str(r.get('reason', '')) + ')')
            except Exception as e:
                log_event(f'⚠️ funding_rotation error: {e}\\n' + traceback.format_exc())

        # ── Mean Reversion Extreme x10 (ОТКЛЮЧЕНО 01.08.2026) ──
        if MEAN_REVERT_ENABLED:
            try:
                mr_result = await run_in_thread(check_mean_revert, positions)
                mean_alerts, mean_entries = mr_result[0] if isinstance(mr_result[0], tuple) else (mr_result[0] or [], [])
                for msg in (mean_alerts or []):
                    add_alert('ENTRY', msg)
                for entry_info in (mean_entries or []):
                    try:
                        sym = entry_info['symbol']
                        side = entry_info['side']
                        entry_allowed, risk_reason = risk_check(positions or {}, new_symbol=sym, new_side=side)
                        if not entry_allowed:
                            log_event(f'🛑 Risk blocked mean_revert {sym}: {risk_reason}')
                            continue
                        exec_result = await _maybe_execute(execute_mean_revert, entry_info, 'mean_revert')
                        ok = exec_result[0] if isinstance(exec_result, tuple) else exec_result
                        if ok:
                            log_event(f'📊 Mean Revert Entry: {entry_info}')
                            record_alert('ENTRY', symbol=sym)
                            _note_entry(positions, sym, side)
                    except Exception as e:
                        log_event(f'⚠️ mean_revert execute error: {e}')
            except Exception as e:
                log_event(f'⚠️ mean_revert error: {e}\n' + traceback.format_exc())

        # ── BB Scalping M5/M15 x10 ──
        try:
            sc_result = await run_in_thread(check_scalp_signals, positions, 0)
            scalp_alerts, scalp_entries = sc_result[0] if isinstance(sc_result[0], tuple) else (sc_result[0] or [], [])
            for msg in (scalp_alerts or []):
                add_alert('ENTRY', msg)
            for entry_info in (scalp_entries or []):
                try:
                    sym = entry_info['symbol']
                    side = entry_info['side']
                    entry_allowed, risk_reason = risk_check(positions or {}, new_symbol=sym, new_side=side)
                    if not entry_allowed:
                        log_event(f'🛑 Risk blocked scalp {sym}: {risk_reason}')
                        continue
                    exec_result = await _maybe_execute(execute_scalp, entry_info, 'scalp')
                    ok = exec_result[0] if isinstance(exec_result, tuple) else exec_result
                    if ok:
                        log_event(f'⚡ Scalp Entry: {entry_info}')
                        record_alert('ENTRY', symbol=sym)
                        _note_entry(positions, sym, side)
                except Exception as e:
                    log_event(f'⚠️ scalp execute error: {e}')
        except Exception as e:
            log_event(f'⚠️ bb_scalp error: {e}\n' + traceback.format_exc())

    # Разбор overbought (всегда, независимо от наличия позиций)
    overbought_result = await ob_future
    if not isinstance(overbought_result, Exception) and overbought_result:
        overbought_msgs, _ = overbought_result if isinstance(overbought_result, tuple) else (overbought_result, None)
        if isinstance(overbought_msgs, list):
            for msg in overbought_msgs:
                add_alert('INFO', msg)

    # DCA
    if not rpc_state.get("paused"):
        dca_msgs = await run_in_thread(check_dca, positions)
        for msg in (dca_msgs[0] or []):
            add_alert('ENTRY', msg)
            send_high_alert(msg, level='ENTRY')  # Push: ⚡ на телефон
            # ── v8.1: DCA counter ──
            try:
                sym = msg.split()[0] if msg else ''
                if sym:
                    sync_db.inc_dca_for_symbol(sym)
            except Exception as e:
                log_event(f'⚠️ main_async: DCA counter inc: {type(e).__name__}: {e}')

    # Partial TP (каждые 4 цикла)
    if cycle_count % 4 == 0:
        ptp_msgs = await run_in_thread(check_partial_tp, positions)
        for msg in (ptp_msgs[0] or []):
            add_alert('TP', msg)
            send_high_alert(msg, level='TP')  # Push: ⚡ на телефон
            # ── v8.1: partial TP counter ──
            try:
                sym = msg.split()[0] if msg else ''
                if sym:
                    sync_db.inc_partial_tp_for_symbol(sym)
            except Exception as e:
                log_event(f'⚠️ main_async: partial TP counter inc: {type(e).__name__}: {e}')

    # Ждём параллельные задачи
    if tasks:
        raw_results = await asyncio.gather(*tasks, return_exceptions=True)
        for i, item in enumerate(raw_results):
            if isinstance(item, Exception):
                log_event(f'⚠️ heavy task {i} failed: {item}')
                continue
            _result, err = item if isinstance(item, tuple) else (item, None)
            if err:
                log_event(f'⏱️ heavy task {i}: timeout — {err}')

    # ── Просроченные лимитки: свои (`ae_…`) снимаем, чужие — только алерт ──
    # Ручные лимитки пользователя не отличить по createType (Bybit ставит
    # CreateByUser и у ордеров бота), но бот пишет свой orderLinkId (`ae_…`),
    # поэтому авто-снятие идёт по префиксу, а не по типу создания.
    try:
        cancel_msgs, _cancel_err = await run_in_thread(
            cancel_expired_bot_orders, orders or {}, time.time(), timeout=5
        )
        if isinstance(cancel_msgs, list):
            for msg in cancel_msgs:
                log_event(msg)
    except Exception as e:
        log_event(f'⚠️ auto-cancel stale orders: {e}')

    try:
        stale_msgs, _stale_err = await run_in_thread(
            report_expired_orders, orders or {}, time.time(), timeout=5
        )
        if stale_msgs:
            for msg in stale_msgs:
                log_event(msg)
                add_alert('INFO', msg)
    except Exception as e:
        log_event(f'⚠️ stale orders check: {e}')

    # ── Авто-вход (после всех проверок) ──
    try:
        # ── Risk Manager: проверка перед авто-входом ──
        if _entries_paused():
            log_event('⏸ ENTRY auto_entry пропущен: пауза')
            entries = ([], None)
        else:
            # 150с: замер 12.11 — скан 18 символов занимает 100-103с (REST funding +
            # kline + стакан + LLM-судья на каждый). При 90с цикл уходил в таймаут и
            # пост-обработка (risk_check/алерты) терялась, хотя ордера уже стояли.
            entries = await run_in_thread(_auto_entry_single_flight, positions or {}, timeout=150)
        for entry in (entries[0] or []):
            # Извлекаем символ из строки входа для проверки риска
            import re
            sym = None
            sym_match = re.search(r'\b([A-Z]+USDT)\b', entry)
            if sym_match:
                sym = sym_match.group(1)
                side = 'Sell' if 'SHORT' in entry else 'Buy'
                entry_allowed, risk_reason = risk_check(positions or {}, new_symbol=sym, new_side=side)
                if not entry_allowed:
                    log_event(f'🛑 Risk blocked auto-entry {sym}: {risk_reason}')
                    continue
            add_alert('ENTRY', entry)
            send_telegram_alert(entry)
            record_alert('ENTRY', symbol=sym)
            _note_entry(positions, sym, side if sym else None)
    except Exception as e:
        log_event(f'⚠️ auto_entry error: {e}')

    # ── Auto-TP: ATR-based тейк-профиты ──
    try:
        tp_actions, _tp_err = await run_in_thread(auto_take_profit, positions or {}, orders or {})
        if tp_actions:
            await run_in_thread(apply_auto_tp, tp_actions)
    except Exception as e:
        log_event(f'⚠️ auto_tp error: {e}')

    elapsed = time.time() - t0
    log_event(f'⚡ heavy cycle #{cycle_count} done in {elapsed:.2f}s')


# ═══════════════════════════════════════════════════════════
# Главный async-цикл
# ═══════════════════════════════════════════════════════════

async def async_main_loop():
    """Async главный цикл — замена main_loop()."""
    global SHUTDOWN_EVENT
    SHUTDOWN_EVENT = asyncio.Event()
    if SHUTDOWN:                      # сигнал пришёл до старта цикла
        SHUTDOWN_EVENT.set()

    cfg = Config()
    CYCLE_SECONDS = cfg.monitor.cycle_seconds
    HEAVY_CYCLE = cfg.monitor.heavy_cycle

    # ── Фаза 6.3: Проверить WS Full feature flag ──
    _WS_FULL_ENABLED = os.environ.get('BYBIT_WS_FULL_ENABLED', '0') == '1'
    _last_rest_sync = 0.0  # время последнего REST-сверочного опроса
    _REST_SYNC_INTERVAL = 60.0  # REST-сверка раз в 60 сек

    log_event('🚀 Async main loop v2 started' + (' [WS FULL]' if _WS_FULL_ENABLED else ''))
    print(f"[{datetime.now().astimezone():%H:%M:%S}] 🚀 Async main loop: cycle={CYCLE_SECONDS}s heavy={HEAVY_CYCLE}"
          + (' WS_FULL=ON' if _WS_FULL_ENABLED else ''))

    # ── Инициализация метрик за сегодня ──
    try:
        ensure_today()
    except Exception as e:
        log_event(f'⚠️ ensure_today error: {e}')

    # ── Фаза 5.2: Проверить Optuna feature flag ──
    if os.environ.get('BYBIT_OPTUNA_ENABLED', '0') == '1':
        try:
            from .optuna_tuner import load_optuna_params
            optuna_p = load_optuna_params()
            if optuna_p:
                log_event(f'📊 Optuna ENABLED: {len(optuna_p)} symbols loaded')
                print(f'[{datetime.now().astimezone():%H:%M:%S}] 📊 Optuna: {len(optuna_p)} symbols with tuned params')
            else:
                log_event('📊 Optuna ENABLED but no params found — run optuna_tuner first')
        except Exception as e:
            log_event(f'⚠️ Optuna init: {e}')

    # Инициализация watchlist
    await run_in_thread(rotate_watchlist)

    # Загружаем начальные позиции (REST — WS ещё не инициализирован)
    old_positions, _ = await async_positions_snapshot()
    # _last_rest_sync инициализирован выше (0.0)

    # Стартовая проверка SL
    if old_positions:
        sl_alerts, _ = await run_in_thread(manage_sl, old_positions, 0)
        if isinstance(sl_alerts, list):
            for a in sl_alerts:
                add_alert('SL', a)

    # RPC — запускаем в отдельном потоке (как в main.py)
    rpc_thread = None
    try:
        from .rpc import start_rpc_server
        rpc_bind = cfg.rpc.bind
        rpc_port = cfg.rpc.port
        rpc_thread = threading.Thread(
            target=start_rpc_server,
            args=(rpc_port, rpc_bind),
            daemon=True,
        )
        rpc_thread.start()
        log_event(f'📡 RPC server on {rpc_bind}:{rpc_port} (thread)')
    except Exception as e:
        log_event(f'⚠️ RPC start error: {e}')

    # WebSocket push-сервер для real-time дашборда (:8767)
    try:
        from .rpc import start_ws_server
        start_ws_server(port=8768, bind='127.0.0.1')
        log_event('📡 WebSocket push server on 127.0.0.1:8768 (real-time dashboard)')
    except Exception as e:
        log_event(f'⚠️ WS push server start error: {e}')

    # WebSocket — в потоке (публичный + приватный при BYBIT_WS_FULL_ENABLED=1)
    try:
        from .ws_client import is_full_enabled as ws_full
        from .ws_client import start as ws_start
        ws_thread = threading.Thread(target=ws_start, daemon=True)
        ws_thread.start()
        if ws_full():
            log_event('📡 WebSocket clients started: public + private (FULL mode)')
        else:
            log_event('📡 WebSocket client started (public only)')
    except Exception as e:
        log_event(f'⚠️ WS start error: {e}')

    cycle = 0
    prev_positions, prev_orders = {}, {}  # последний удачный снапшот (fallback при таймауте)

    while not SHUTDOWN:
        try:
            cycle += 1
            t0 = time.monotonic()

            # ── Импорт истории Bybit (закрытые PnL) — раз в 10 циклов ──
            if cycle % 10 == 0:
                try:
                    await run_in_thread(_import_bybit_trades, DATA_DIR)
                except Exception as e:
                    log_event(f'⚠️ bybit history import: {e}')

            if cycle <= 2 or cycle % 10 == 0:
                log_event(f'🔄 cycle #{cycle}: starting...')

            # ── Параллельная загрузка позиций + ордеров ──
            # Фаза 6.3: при BYBIT_WS_FULL_ENABLED=1 — WS-push с REST-сверкой
            # Жёсткий таймаут 20с (< цикла 30с): httpx keep-alive может виснуть на Bybit
            try:
                new_positions, new_orders, _last_rest_sync = await asyncio.wait_for(
                    async_positions_snapshot_ws(_last_rest_sync, _REST_SYNC_INTERVAL),
                    timeout=20.0
                )
                prev_positions, prev_orders = dict(new_positions), dict(new_orders)
                _pending_reconcile(new_positions)
            except TimeoutError:
                # Пустой снапшот = слепой цикл (manage_sl/auto_tp не увидят позиций) — держим прошлый.
                log_event(f'⚠️ positions snapshot TIMEOUT (20s) — прошлый снапшот ({len(prev_positions)} поз.)')
                new_positions, new_orders = dict(prev_positions), dict(prev_orders)
            except Exception as e:
                log_event(f'⚠️ positions snapshot error: {e} — прошлый снапшот ({len(prev_positions)} поз.)')
                new_positions, new_orders = dict(prev_positions), dict(prev_orders)

            if SHUTDOWN:
                break

            # ── Обновляем RPC-состояние ──
            try:
                from .rpc import rpc_state as _rpc_state
                from .rpc import update_health as _rpc_health
                _rpc_health(alive=True, cycle_count=cycle)
                _rpc_state['alive'] = True
                _rpc_state['cycle_count'] = cycle
                _rpc_state['last_cycle'] = time.time()
            except Exception as e:
                log_event(f'⚠️ RPC state update error: {e}')

            # ── Health-файл ──
            await run_in_thread(
                lambda: HEALTH_FILE.write_text(str(int(time.time())))
            )

            # ── Лёгкие проверки (каждый цикл) ──
            # BlackSwan v2: корреляционная паника
            if new_positions:
                try:
                    from .risk_manager import check_correlation_panic
                    panic_reason, _ = await run_in_thread(check_correlation_panic, new_positions)
                    if panic_reason:
                        log_event(f'🦢 BLACKSWAN ALERT: {panic_reason}')
                        send_high_alert(f'🦢 BLACKSWAN: {panic_reason}\n\nЗакрыть красные позиции? Напиши «да»', level='CRITICAL')
                        # v9.1: только алерт, без авто-закрытия. Ждём команду пользователя.
                except Exception as e:
                    log_event(f'⚠️ blackswan check error: {e}')
            if new_positions:
                # Unified SL — все механизмы в одном, 1 API-вызов на позицию
                sl_msgs, _ = await run_in_thread(manage_sl, new_positions, cycle)
                if isinstance(sl_msgs, list):
                    for a in sl_msgs:
                        add_alert('SL', a)

                # ── V10: Time exit — закрыть позиции-зомби (каждый цикл) ──
                try:
                    from .time_exit import apply_time_exits, check_time_exit
                    stale, _ = await run_in_thread(check_time_exit, new_positions, new_orders)
                    if stale:
                        result, _ = await run_in_thread(apply_time_exits, stale)
                        if isinstance(result, dict) and result.get('closed', 0) > 0:
                            log_event(f"⏰ Time exit: {result['closed']}/{len(stale)} closed")
                except Exception as e:
                    log_event(f'⚠️ time_exit error: {e}')

                # Маржа
                # Замки: серия стопов / пауза пары. Пересчёт каждый цикл —
                # иначе замок живёт до рестарта и после истечения не снимается.
                await run_in_thread(protections.evaluate)

                margin_msgs, _ = await run_in_thread(check_margin_utilization, new_positions)
                if isinstance(margin_msgs, list):
                    for msg in margin_msgs:
                        add_alert('STOP', msg)
                        send_telegram_alert(msg, level='STOP')

            # ── Flat-алармы по цене (латч по flatline) — каждый цикл, даже без позиций ──
            flat_msgs, _ = await run_in_thread(check_flat_alarms, new_positions or {})
            if isinstance(flat_msgs, list):
                for item in flat_msgs:
                    if not (isinstance(item, tuple) and len(item) == 2):
                        continue
                    kind, msg = item
                    if kind == 'alarm':
                        add_alert('STOP', msg)
                        send_telegram_alert(msg, level='STOP')
                    else:
                        add_alert('INFO', msg)

            # ── Risk Manager: circuit breaker check (каждый цикл) ──
            risk_result, _risk_err = await run_in_thread(
                risk_check, new_positions or {}
            )
            if isinstance(risk_result, tuple) and len(risk_result) == 2:
                cb_allowed, cb_reason = risk_result
            else:
                cb_allowed, cb_reason = True, ''
            if not cb_allowed and is_circuit_breaker_active():
                if cycle % 10 == 0:  # логируем не каждый цикл
                    log_event(f'🛑 CIRCUIT BREAKER ACTIVE: {str(cb_reason)[:200]}')
                # Обновляем RPC-состояние
                from .rpc import rpc_state as _rpc
                _rpc['circuit_breaker'] = True
                _rpc['circuit_breaker_reason'] = str(cb_reason)
            else:
                from .rpc import rpc_state as _rpc
                _rpc['circuit_breaker'] = False
                _rpc['circuit_breaker_reason'] = ''

            # ── Тяжёлый цикл ──
            if SHUTDOWN:
                break
            await heavy_cycle_async(cfg, new_positions, cycle, new_orders)
            if SHUTDOWN:
                break

            # ── SL re-entry (тоже ВХОД: на паузе молчит) ──
            if new_positions and not _entries_paused():
                reentry_msgs, _ = await run_in_thread(check_sl_reentry, new_positions)
                if isinstance(reentry_msgs, list):
                    for msg in reentry_msgs:
                        add_alert('ENTRY', msg)

            # ── Отчётность ──
            try:
                label = should_send_summary()
                if label:
                    await run_in_thread(send_summary, label)
                await run_in_thread(check_profit_triggers, new_positions)
            except Exception as e:
                log_event(f'⚠️ reporting error: {e}')

            # ── A/B-тест: логирование статуса (каждые 10 циклов) ──
            if cycle % 10 == 0:
                try:
                    from .ab_test import get_status as _ab_status
                    from .ab_test import is_ab_enabled
                    if is_ab_enabled():
                        ab = _ab_status()
                        if isinstance(ab, dict) and (ab.get('significance') or {}).get('verdict', '') not in ('', 'недостаточно данных'):
                            sig = ab.get('significance') or {}
                            log_event(f'🧪 A/B вердикт: {sig.get("verdict", "?")} '
                                      f'(p_boot={sig.get("p_value_bootstrap")})')
                except Exception as e:
                    log_event(f'⚠️ ab_status log: {e}')

            # ── Self-learning + Post-trade анализ (v6: event-driven trigger) ──
            try:
                from .journal.self_learn import (
                    apply_journal_insights as _apply_insights,
                )
                from .journal.self_learn import (
                    mark_self_learn_run as _mark_learn,
                )
                from .journal.self_learn import (
                    should_run_self_learn_v6 as _should_learn,
                )
            except ImportError:
                _should_learn = lambda c=cycle: c % 720 == 1
                _mark_learn = lambda: None
                _apply_insights = None

            if _should_learn():
                _mark_learn()
                try:
                    from .journal.adapter import load_from_sqlite
                    from .post_trade import analyze_clusters as _cluster_analysis

                    # Загружаем из SQLite (SSOT) — адаптер создаёт парные entry+close сделки
                    result = await run_in_thread(load_from_sqlite)
                    journal = result[0] if isinstance(result, tuple) else result
                    # adjustments определяются только в ветке с закрытыми сделками, а
                    # читаются ниже (save_params_version) — без этой строки суточный блок
                    # падал UnboundLocalError при пустом journal (29.12.2026).
                    adjustments = None
                    if journal and 'error' not in journal:
                        p = journal.get('profile', {})
                        log_event(f'🧠 Self-learn: {p.get("total_trades",0)} trades, '
                                  f'WR={p.get("win_rate",0):.1%}, PnL=${p.get("total_pnl",0):.0f}')
                        adjustments = await _apply_insights(journal, cfg)
                        if adjustments:
                            log_event(f'🧠 Self-learn adjustments: {list(adjustments.keys())}')

                    else:
                        log_event(f'⚠️ self_learn: {journal.get("error", "no data")}' if journal else '⚠️ self_learn: no data')

                    clusters = _cluster_analysis()
                    if clusters:
                        blocked = clusters.get('blocked', [])
                        if blocked:
                            log_event(f'🚫 Post-trade блок: {len(blocked)} кластеров')

                    # ── NEW v5: regime-aware stats ──
                    try:
                        from .journal.self_learn import get_regime_aware_stats
                        regime_stats, _regime_err = await run_in_thread(get_regime_aware_stats)
                        if regime_stats:
                            summary = ', '.join(
                                f'{r}:{s["trades"]}t/{s["win_rate"]:.0%}WR'
                                for r, s in sorted(regime_stats.items())
                            )
                            log_event(f'📊 Regime stats: {summary}')
                    except Exception as e:
                        log_event(f'⚠️ main_async: regime-aware stats: {type(e).__name__}: {e}')

                    # ── NEW v6: feature importance ──
                    try:
                        from .journal.self_learn import track_filter_performance
                        filter_perf, _filter_err = await run_in_thread(track_filter_performance)
                        if filter_perf:
                            useful = [f for f, p in filter_perf.items() if p.get("useful")]
                            useless = [f for f, p in filter_perf.items() if not p.get("useful")]
                            if useful or useless:
                                log_event(f'🔍 Filters: useful={useful}, weak={useless}')
                    except Exception as e:
                        log_event(f'⚠️ main_async: filter performance tracking: {type(e).__name__}: {e}')

                    # ── NEW v7-10: composite score + stress test + v10 features ──
                    try:
                        # Загружаем сырые трейды из SQLite (с pnl!)
                        import sqlite3 as _sql_raw

                        from .journal.self_learn import (
                            causal_analysis,
                            composite_score_v8,
                            detect_anomalous_trades,
                            get_params_for_regime,
                            monte_carlo_stress_test_v9,
                            save_params_version,
                            stress_test_params,
                            weighted_composite_score,
                        )
                        raw_db = Path.home() / ".local" / "share" / "bybit-ws" / "state.db"
                        raw_trades = []
                        if raw_db.exists():
                            conn = _sql_raw.connect(str(raw_db))
                            conn.row_factory = _sql_raw.Row
                            raw_trades = [
                                {"pnl": float(r["pnl"] or 0), "hold_hours": float(r["hold_hours"] or 0),
                                 "closed_at": r["closed_at"], "entry_at": r["entry_at"]}
                                for r in conn.execute(
                                    "SELECT pnl, hold_hours, closed_at, entry_at FROM trade_history "
                                    "WHERE closed_at IS NOT NULL ORDER BY entry_at"
                                ).fetchall()
                            ]
                            conn.close()

                        if raw_trades:
                            # V10: exponential decay composite
                            wcs = weighted_composite_score(raw_trades)
                            log_event(f'📊 Decay-Composite: score={wcs["score"]:.2f} WR={wcs["wr"]:.0%} '
                                      f'PF={wcs["pf"]} Sharpe={wcs["sharpe"]} DD=${wcs["max_dd"]:.0f} Hold={wcs["avg_hold"]:.0f}h')

                            # V8: adaptive weights composite
                            cs = composite_score_v8(raw_trades)
                            log_event(f'📊 Composite[{cs["regime"]}]: score={cs["score"]:.2f} '
                                      f'WR={cs["wr"]:.0%} PF={cs["pf"]} Sharpe={cs["sharpe"]} '
                                      f'DD=${cs["max_dd"]:.0f} Hold={cs["avg_hold"]:.0f}h')

                            # V10: causal
                            cause = causal_analysis(raw_trades)
                            if cause != "STABLE":
                                log_event(f'🔬 Causal: {cause} (WR drop analysis)')

                            # V8: anomaly filter
                            anomaly_result = detect_anomalous_trades(raw_trades)
                            if anomaly_result["anomalous_count"] > 0:
                                log_event(f'🔍 Anomaly: {anomaly_result["anomalous_count"]} outliers '
                                          f'(threshold=${anomaly_result["iqr_threshold"]})')

                            # V7-9: stress tests
                            current_regime_params = get_params_for_regime()
                            st = stress_test_params(current_regime_params, raw_trades)
                            if not st["passed"]:
                                log_event(f'⚠️ Stress test FAILED: '
                                          f'{[s["name"] for s in st["scenarios"] if not s["would_survive"]]}')

                            mc9 = monte_carlo_stress_test_v9(current_regime_params, 500)
                            log_event(f'📉 MC-v9: prob_ruin={mc9["prob_ruin"]:.1%} '
                                      f'p5=${mc9["p5_loss"]} median=${mc9["median_loss"]}')

                            # V8: parameter versioning
                            if adjustments:
                                ver = save_params_version(adjustments, "self_learn")
                                log_event(f'📝 v{ver}')
                    except Exception as e:
                        log_event(f'⚠️ main_async: self_learn composite/stress block: {type(e).__name__}: {e}')

                    # ── V9: ensemble bandit status ──
                    try:
                        from .journal.self_learn import (
                            get_regime_drift_detector,
                            load_ensemble,
                        )
                        ensemble = load_ensemble()
                        best_all = ensemble.get_all_best()
                        for regime, best in best_all.items():
                            if best.get("trades", 0) > 0:
                                log_event(f'🎰 Bandit[{regime}]: {best["params"]["min_score"]}/{best["params"]["sl_pct"]}%/{best["params"]["tp_mult"]}× WR={best["wr"]:.0%} trades={best["trades"]}')

                        # V9: regime-aware drift
                        rdd = get_regime_drift_detector()
                        rdd_status = rdd.get_status()
                        if rdd_status["drift_detected"]:
                            log_event(f'🚨 Regime Drift: {rdd_status["drift_regime"]} since {rdd_status["drift_since"]}')
                    except Exception as e:
                        log_event(f'⚠️ main_async: ensemble bandit / regime drift status: {type(e).__name__}: {e}')

                    # ── NEW v8: drift detector ──
                    try:
                        from .journal.self_learn import get_drift_detector as _get_dd
                        dd = _get_dd()
                        status = dd.get_status()
                        if status["drift_detected"]:
                            log_event(f'🚨 DRIFT DETECTED: WR={status["current_wr"]:.1%} '
                                      f'vs baseline={status["baseline_wr"]:.1%} '
                                      f'delta={status["drift_delta"]:.1%}')
                    except Exception as e:
                        log_event(f'⚠️ main_async: drift detector status: {type(e).__name__}: {e}')
                except Exception as e:
                    log_event(f'⚠️ self_learn error: {e}')

            # ── Ончейн-наблюдение (раз в сутки, по mtime onchain.json) ──
            try:
                from .onchain import check as _onchain_check
                _oc_alert, _oc_err = await run_in_thread(_onchain_check)
                if _oc_err:
                    log_event(f'⚠️ onchain: {_oc_err}')
                if _oc_alert:
                    send_telegram_alert(_oc_alert)
            except Exception as e:
                log_event(f'⚠️ main_async: onchain block: {type(e).__name__}: {e}')

            elapsed = time.monotonic() - t0
            if cycle % 10 == 0:
                pos_count = len(new_positions) if new_positions else 0
                ord_count = len(new_orders) if new_orders else 0
                log_event(f'⚡ cycle #{cycle}: {pos_count} pos, {ord_count} orders in {elapsed:.2f}s')

            # Кешируем для следующего цикла
            old_positions = new_positions

            # ── Дайджест CONFLUENCE: копим события, шлём раз в час ──
            # Раньше каждый конфлюенс 3/3 уходил отдельным сообщением (до 70/час).
            try:
                from .alerts import flush_confluence_digest
                await run_in_thread(flush_confluence_digest)
            except Exception as e:
                log_event(f'⚠️ main_async: confluence digest: {type(e).__name__}: {e}')

            # ── WebSocket push для real-time дашборда ──
            try:
                from .rpc import ws_broadcast
                pos_list = []
                if new_positions:
                    for sym, p in new_positions.items():
                        p = dict(p)
                        p['symbol'] = sym
                        pos_list.append(p)
                ws_broadcast({
                    'positions': pos_list,
                    'monitor': {
                        'alive': True,
                        'cycle_count': cycle,
                        'ts': time.time(),
                    },
                })
            except Exception as e:
                log_event(f'⚠️ main_async: WS push of positions to dashboard: {type(e).__name__}: {e}')

            # Ждём до следующего цикла
            cycle_sec = float(cfg.monitor.cycle_seconds)
            sleep_time = max(0.1, cycle_sec - elapsed)

            await _interruptible_sleep(sleep_time)

        except asyncio.CancelledError:
            break
        except Exception as e:
            import traceback
            log_event(f'⚠️ cycle #{cycle} error: {e}')
            log_event(f'   traceback: {traceback.format_exc()[:500]}')
            await asyncio.sleep(CYCLE_SECONDS)

    log_event('🛑 Async main loop stopped')
    await adb.close()


def run():
    """Точка входа с обработкой сигналов."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def _shutdown():
        request_shutdown()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _shutdown)
        except NotImplementedError as e:
            log_event(f'⚠️ main_async: loop.add_signal_handler: {type(e).__name__}: {e}')

    try:
        loop.run_until_complete(async_main_loop())
    except KeyboardInterrupt as e:
        log_event(f'⚠️ main_async: async_main_loop KeyboardInterrupt: {type(e).__name__}: {e}')
    finally:
        loop.close()


if __name__ == '__main__':
    run()
