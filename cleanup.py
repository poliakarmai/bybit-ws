"""Авто-снятие просроченных сеток и очистка мусорных ордеров."""
from . import GRID_TIMEOUTS, ORDERS_METADATA
from .alerts import add_alert, log_event
from .api import cancel_order
from .snapshot import load_json, save_json


def get_ttl_for_grid(order):
    """Возвращает TTL жизни лимитки в секундах по её виду.

    Смотрит только поле `kind`: для `LIMIT_ENTRY` берётся
    `GRID_TIMEOUTS['M5']`, для всех остальных видов — `GRID_TIMEOUTS['OTHER']`.
    Остальные поля ордера (возраст, статус, символ) не учитываются.
    Побочных эффектов нет, функция чистая и используется и в детекторе, и в алерте.
    """
    if order['kind'] == 'LIMIT_ENTRY':
        return GRID_TIMEOUTS['M5']
    return GRID_TIMEOUTS['OTHER']


# Префиксы orderLinkId, которыми бот помечает СВОИ лимитки входа.
# `ae_` — auto_entry.py (единственное место постановки лимиток входа);
# `te_` — time_exit (маркет-выход, к лимиткам входа не относится).
# Всё остальное (пусто, `h…` из api.py, ручные ордера) — не наше, не трогаем.
BOT_LINK_PREFIXES = ('ae_',)


def is_bot_limit_entry(order) -> bool:
    """Своя лимитка входа? Признак — префикс orderLinkId, а не createType."""
    return str(order.get('orderLinkId') or '').startswith(BOT_LINK_PREFIXES)


def cancel_expired_bot_orders(orders_now, now_ts):
    """Авто-снятие СВОИХ лимиток входа старше TTL.

    Раньше был только alert (`report_expired_orders`): ручные лимитки не отличить
    по createType (Bybit ставит CreateByUser и у ордеров бота). Теперь бот пишет
    свой orderLinkId (`ae_…`), поэтому свои лимитки можно снимать автоматически,
    а чужие по-прежнему не трогать — для них остаётся алерт.

    Возраст: `first_seen` из ORDERS_METADATA, иначе `createdTime`. TTL —
    `get_ttl_for_grid` (2ч для LIMIT_ENTRY). При отмене в ORDERS_METADATA
    ставится `expired_alerted=True`, чтобы alert-only детектор не звонил
    вдогонку в этом же цикле. Возвращает список сообщений (пустой — нечего снимать).
    """
    meta = load_json(ORDERS_METADATA) or {}
    msgs = []
    for key, o in orders_now.items():
        if o.get('kind') != 'LIMIT_ENTRY':
            continue
        if o.get('status') not in ('New', 'PartiallyFilled'):
            continue
        if not is_bot_limit_entry(o):
            continue
        created = (meta.get(key) or {}).get('first_seen')
        if created is None:
            try:
                created = float(o.get('createdTime') or 0) / 1000
            except (TypeError, ValueError):
                continue
        if not created:
            continue
        ttl = get_ttl_for_grid(o)
        age = now_ts - created
        if age <= ttl:
            continue
        if not cancel_order(o['symbol'], o['orderId']):
            msgs.append(f'⚠️ Авто-снятие не удалось: {o["symbol"]} лимитка {age / 3600:.0f}ч')
            continue
        meta.setdefault(key, {})['expired_alerted'] = True
        meta[key]['auto_cancelled'] = now_ts
        msg = (f'🗑️ Авто-снятие: {o["symbol"]} лимитка висела {age / 3600:.0f}ч '
               f'(qty {o.get("qty")} @ ${o.get("price")}), TTL {ttl // 3600}ч — отменена')
        log_event(msg)
        add_alert('INFO', msg)
        msgs.append(msg)
    if msgs:
        save_json(ORDERS_METADATA, meta)
    return msgs

def check_expired_orders(orders_now, prev_orders_snapshot, now_ts):
    """Находит просроченные лимитки и запоминает их первое появление.

    Рассматривает только `kind='LIMIT_ENTRY'` со статусом `New`/`PartiallyFilled`.
    Возраст берётся из `first_seen` в `ORDERS_METADATA`, иначе из `o['createdTime']`;
    если времени нет вовсе, ордер записывается в метаданные с `first_seen = now_ts`
    и в этом проходе не отменяется. Параметр `prev_orders_snapshot` не используется.
    Побочный эффект: перезапись `ORDERS_METADATA` через `save_json()` в любом случае.
    Возвращает список `(symbol, orderId, key, age)` — сами ордера НЕ отменяет.
    """
    to_cancel = []
    meta = load_json(ORDERS_METADATA)
    for key, o in orders_now.items():
        if o['kind'] != 'LIMIT_ENTRY':
            continue
        if o['status'] not in ('New', 'PartiallyFilled'):
            continue
        created_at = None
        if key in meta and 'first_seen' in meta[key]:
            created_at = meta[key]['first_seen']
        elif o.get('createdTime'):
            try:
                created_at = float(o['createdTime']) / 1000
            except Exception as e:
                log_event(f'⚠️ cleanup: {e}')
        if created_at is None:
            if key not in meta:
                meta[key] = {'first_seen': now_ts}
            continue
        ttl = get_ttl_for_grid(o)
        age = now_ts - created_at
        if age > ttl:
            to_cancel.append((o['symbol'], o['orderId'], key, int(age)))
    save_json(ORDERS_METADATA, meta)
    return to_cancel

def apply_cancel_expired(to_cancel):
    """Отменяет просроченные лимитки на бирже по списку из `check_expired_orders`.

    Необратимо: отменяет ордера на бирже вызовом `cancel_order(sym, oid)` и на каждой
    итерации чистит запись из `ORDERS_METADATA` (отдельный load+save на ордер).
    Пишет строку в лог и INFO-алерт на каждую отмену. Блокировок в самой функции нет —
    сериализация только та, что даёт `save_json`/`FileLock` внутри. При исключении
    от `cancel_order` цикл прерывается. Возвращает `None`.
    """
    for sym, oid, key, age in to_cancel:
        log_event(f'⏰ Просрочен {sym}/{oid[:8]}: возраст {age//60}м')
        cancel_order(sym, oid)
        meta = load_json(ORDERS_METADATA)
        meta.pop(key, None)
        save_json(ORDERS_METADATA, meta)
        add_alert('INFO', f'🗑️ Авто-снятие: {sym} лимитка не сработала за {age//60}м — отменена')

def report_expired_orders(orders_now, now_ts):
    """Лимитки старше GRID_TIMEOUTS — только АЛЕРТ, без отмены.

    Авто-отмена небезопасна: Bybit отдаёт `createType='CreateByUser'` и для
    ордеров бота (замер 18.10: 25 TP-лимиток бота — CreateByUser), поэтому
    ручные лимитки пользователя от ордеров бота этим полем не отличить, а
    `orderLinkId` пишут только dca.py и recycle.py. Уборщик, отменяющий всё
    старше TTL, снёс бы ручные заявки (18.10 на бирже: ZKUSDT $139, GRAMUSDT
    $54+$54, NMRUSDT $12.6, возраст 7ч–11.6д).
    ponytail: alert-only; отмена — когда все места постановки начнут писать
    свой orderLinkId-префикс.

    Дедуп — флагом `expired_alerted` в ORDERS_METADATA: один алерт на ордер.
    """
    meta = load_json(ORDERS_METADATA) or {}
    msgs = []
    for key, o in orders_now.items():
        # LIMIT_ENTRY (Buy без reduce) и OTHER (Sell без reduce) — оба лимитные входы;
        # TP/SL отсекаются выше. Замер 18.10: NMRUSDT Sell-лимитка 11.6д была OTHER.
        if o.get('kind') not in ('LIMIT_ENTRY', 'OTHER'):
            continue
        if o.get('status') not in ('New', 'PartiallyFilled'):
            continue
        try:
            created = float(o.get('createdTime') or 0) / 1000
        except (TypeError, ValueError):
            continue
        if not created:
            continue
        age = now_ts - created
        if age <= get_ttl_for_grid(o):
            continue
        if meta.get(key, {}).get('expired_alerted'):
            continue
        meta.setdefault(key, {})['expired_alerted'] = True
        msgs.append(f'⏰ Лимитка {o["symbol"]} висит {age / 3600:.0f}ч '
                    f'(qty {o["qty"]} @ ${o["price"]}), TTL {get_ttl_for_grid(o) // 3600}ч — снять вручную')
    if msgs:
        save_json(ORDERS_METADATA, meta)
    return msgs


def clean_stale_orders(positions, orders):
    """Снимает SL/TP-ордера, оставшиеся без позиции.

    Необратимо: отменяет ордера на бирже вызовом `cancel_order(...)`. Считает «мусором»
    только записи с `kind` в `('SL', 'TP')`, чей `symbol` отсутствует среди ключей
    `positions`; лимитки входа (`LIMIT_ENTRY`) не трогает никогда. Метрики берутся из
    `trigger` или `price` для человекочитаемой строки. Возвращает список отформатированных
    сообщений об отменённых ордерах (пустой список — чистить было нечего).
    """
    cleaned = []
    active_syms = set(positions.keys())
    for o in orders.values():
        if o['kind'] in ('SL', 'TP') and o['symbol'] not in active_syms:
            cancel_order(o['symbol'], o['orderId'])
            cleaned.append(f'🗑️ Мусор {o["kind"]} {o["symbol"]} @ ${o.get("trigger") or o.get("price"):.4f} — позиции нет')
    return cleaned
