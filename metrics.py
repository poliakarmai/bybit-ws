"""Метрики успешности."""
import json
from datetime import UTC, datetime

from . import METRICS_FILE
from .file_utils import safe_json_write


def _today_key():
    return datetime.now(UTC).strftime('%Y-%m-%d')

def _load_metrics():
    """Безопасная загрузка metrics.json с fallback на пустой словарь."""
    try:
        with open(METRICS_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

def record_alert(level, is_false=False, symbol=None):
    """Записать алерт в метрики. symbol — тикер (напр. 'BTCUSDT')."""
    metrics = _load_metrics()
    today = _today_key()
    if today not in metrics:
        metrics[today] = {'tp_real': 0, 'tp_false': 0, 'sl_real': 0, 'sl_false': 0,
                          'entry': 0, 'auto_entry_placed': 0, 'auto_entry_filled': 0,
                          'auto_entry_pnl': 0.0,
                          'tp_coins': [], 'sl_coins': [], 'entry_coins': []}
    m = metrics[today]
    # Ensure coin lists exist (backward compat)
    for key in ('tp_coins', 'sl_coins', 'entry_coins'):
        if key not in m:
            m[key] = []
    
    coin = symbol.replace('USDT', '') if symbol else None
    if level == 'TP':
        if is_false: m['tp_false'] += 1
        else: m['tp_real'] += 1
        if coin and coin not in m['tp_coins']:
            m['tp_coins'].append(coin)
    elif level == 'SL':
        if is_false: m['sl_false'] += 1
        else: m['sl_real'] += 1
        if coin and coin not in m['sl_coins']:
            m['sl_coins'].append(coin)
    elif level == 'ENTRY':
        m['entry'] += 1
        if coin and coin not in m['entry_coins']:
            m['entry_coins'].append(coin)
    safe_json_write(METRICS_FILE, metrics)

def record_auto_entry(placed=False, filled=False, pnl=0.0, symbol=None):
    """Учесть авто-вход в счётчиках текущей UTC-даты и сохранить metrics.json.

    Данные живут в файле ``METRICS_FILE``, а не в памяти: функция читает его
    через ``_load_metrics()`` (пустой dict при отсутствии/битом JSON),
    инкрементит ``auto_entry_placed``/``auto_entry_filled``, накапливает
    ``auto_entry_pnl`` и дописывает тикер без суффикса ``USDT`` в
    ``entry_coins`` (только при ``filled``, без дублей). Запись — через
    ``safe_json_write``, то есть перезапись файла целиком; конкурентная
    запись из другого процесса может потерять чужое обновление — блокировки
    здесь нет.
    """
    metrics = _load_metrics()
    today = _today_key()
    if today not in metrics:
        metrics[today] = {'tp_real': 0, 'tp_false': 0, 'sl_real': 0, 'sl_false': 0,
                          'entry': 0, 'auto_entry_placed': 0, 'auto_entry_filled': 0,
                          'auto_entry_pnl': 0.0,
                          'tp_coins': [], 'sl_coins': [], 'entry_coins': []}
    m = metrics[today]
    for key in ('tp_coins', 'sl_coins', 'entry_coins'):
        if key not in m:
            m[key] = []
    
    if placed: m['auto_entry_placed'] += 1
    if filled: m['auto_entry_filled'] += 1
    m['auto_entry_pnl'] += pnl
    
    coin = symbol.replace('USDT', '') if symbol else None
    if filled and coin and coin not in m['entry_coins']:
        m['entry_coins'].append(coin)
    
    safe_json_write(METRICS_FILE, metrics)


def ensure_today():
    """Гарантирует что today есть в metrics.json (даже без событий)."""
    try:
        with open(METRICS_FILE) as f:
            metrics = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        metrics = {}
    today = _today_key()
    if today not in metrics:
        metrics[today] = {'tp_real': 0, 'tp_false': 0, 'sl_real': 0, 'sl_false': 0,
                          'entry': 0, 'auto_entry_placed': 0, 'auto_entry_filled': 0,
                          'auto_entry_pnl': 0.0,
                          'tp_coins': [], 'sl_coins': [], 'entry_coins': []}
        safe_json_write(METRICS_FILE, metrics)

def get_metrics():
    """Вернуть метрики только за текущую UTC-дату (``{}`` если записи нет).

    Читает файл ``METRICS_FILE`` на каждый вызов и возвращает вложенный
    словарь дня, а не весь файл и не копию — изменять его на месте бессмысленно,
    пока не сохранён через ``safe_json_write``. Ошибки чтения/парсинга
    проглатываются в ``_load_metrics()`` и дают пустой результат.
    """
    metrics = _load_metrics()
    today = _today_key()
    return metrics.get(today, {})

def print_metrics():
    """Напечатать сводку метрик за текущую UTC-дату в stdout.

    Побочных эффектов, кроме печати, нет: файл не пишется и не меняется.
    Отсутствующие ключи подставляются нулями через ``m.get(...)``; средний
    PnL авто-входа печатается только при ``auto_entry_filled > 0`` — защита
    от деления на ноль.
    """
    m = get_metrics()
    print(f"📊 Метрики за {_today_key()}:")
    print(f"   TP: {m.get('tp_real',0)} реальных / {m.get('tp_false',0)} ложных")
    print(f"   SL: {m.get('sl_real',0)} реальных / {m.get('sl_false',0)} ложных")
    print(f"   ENTRY: {m.get('entry',0)}")
    
    tp_coins = m.get('tp_coins', [])
    sl_coins = m.get('sl_coins', [])
    entry_coins = m.get('entry_coins', [])
    if tp_coins:
        print(f"   TP монеты: {', '.join(tp_coins)}")
    if sl_coins:
        print(f"   SL монеты: {', '.join(sl_coins)}")
    if entry_coins:
        print(f"   Входы: {', '.join(entry_coins)}")
    
    print(f"   Авто-входы: {m.get('auto_entry_placed',0)} выставлено / {m.get('auto_entry_filled',0)} сработало")
    if m.get('auto_entry_filled', 0) > 0:
        print(f"   Средний PnL авто-входа: ${m['auto_entry_pnl']/m['auto_entry_filled']:+.2f}")
