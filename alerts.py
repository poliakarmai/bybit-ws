"""Подсистема алертов + дедупликация v2.

v2: двухуровневая дедупликация:
  1. Category-cooldown: (level, symbol) — не чаще раза в TTL на символ
  2. Normalized hash: сообщение без цифр — защита от BB%-дрифта
"""

import hashlib
import json
import os
import re
import subprocess
import time
from datetime import UTC, datetime

from .constants import (
    ALERT_DEDUP_FILE,
    ALERT_DEDUP_TTL,
    ALERTS,
    ALERTS_LOG,
    EVENTS_LOG,
    HERMES_BIN,
    safe_run,
)
from .file_utils import safe_json_write
from .state_db import db  # SQLite-дедупликация (persistent)

# Минимальный интервал между алертами одного типа на один символ
CATEGORY_COOLDOWN = {
    "STOP": 600,       # 10 мин — SL/ликвидации
    "TP": 300,         # 5 мин — тейк-профиты
    "ENTRY": 300,      # 5 мин — входы
    "INFO": 120,       # 2 мин — инфо (перегрев и т.д.)
    "CONFLUENCE": 1800,  # 30 мин — сильный конфлюенс 3/3 (Фаза 4.3.4)
}


def _extract_symbol(msg):
    """Извлечь символ из сообщения (напр. 'SOLUSDT', 'BTCUSDT')."""
    m = re.search(r'\b([A-Z0-9]{4,12}USDT)\b', msg)
    return m.group(1) if m else None


def _normalize_msg(msg):
    """Нормализовать сообщение: убрать цифры, цены, проценты, таймстемпы."""
    # Убираем доллар-цены: $1.2345, $123.45
    msg = re.sub(r'\$\d+\.?\d*', '$X', msg)
    # Убираем проценты: 95%, 0.5%
    msg = re.sub(r'\d+\.?\d*%', 'X%', msg)
    # Убираем числа: 123.45, 0.001
    msg = re.sub(r'\b\d+\.?\d*\b', 'N', msg)
    # Схлопываем множественные пробелы
    msg = re.sub(r'\s+', ' ', msg).strip()
    return msg


def log_event(msg):
    """Записать событие в events.log с автоматической ротацией."""
    # Тесты гоняют боевые функции с фикстурами (entry=$100) — не гадим в SSOT-лог.
    import os as _os
    if _os.environ.get('BYBIT_LOG_SILENT') == '1':
        return
    ts = datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S')
    line = f'[{ts}] {msg}\n'

    # Ротация лога при превышении max_size_mb
    try:
        _rotate_if_needed(EVENTS_LOG)
    except Exception as e:
        print(f'⚠️ log rotation error: {e}', file=__import__('sys').stderr, flush=True)

    try:
        with open(EVENTS_LOG, 'a') as f:
            f.write(line)
    except Exception as e:
        print(f'⚠️ log_event write error: {e} | msg={msg[:80]}', file=__import__('sys').stderr, flush=True)
        print(line, end='', file=__import__('sys').stderr, flush=True)


def _rotate_if_needed(log_path: str):
    """Ротация лог-файла при превышении размера."""
    max_size_mb = 50
    max_files = 7
    try:
        from .config import Config
        cfg = Config()
        max_size_mb = cfg.logging.get('max_size_mb', 50)
        max_files = cfg.logging.get('max_files', 7)
    except Exception:
        pass  # фоллбек на дефолты, не спамим в log_event (рекурсия)

    max_bytes = max_size_mb * 1024 * 1024
    if not os.path.exists(log_path):
        return

    size = os.path.getsize(log_path)
    if size < max_bytes:
        return

    # Сдвигаем файлы: events.log → events.log.1 → events.log.2 → ...
    for i in range(max_files, 0, -1):
        src = f'{log_path}.{i-1}' if i > 1 else log_path
        dst = f'{log_path}.{i}'
        if os.path.exists(src):
            if os.path.exists(dst):
                os.remove(dst)
            os.rename(src, dst)
    # Создаём новый пустой файл
    open(log_path, 'w').close()


def add_alert(level, msg):
    """Публикует алерт: в память, в лог-файл и — для важных уровней — в пуш.

    Побочные эффекты тройные. (1) Строка `[HH:MM:SS] [level] msg` добавляется
    в список `ALERTS` в памяти процесса. (2) Она же с полной датой дописывается
    в `ALERTS_LOG` через `open(..., 'a')` (строка 124) — без блокировки и без
    tempfile+replace, то есть параллельная запись из другого потока может
    перемешать строки. (3) Для `level` из `('STOP','TP','ENTRY','CONFLUENCE')`
    вызывается внешняя отправка: `send_push(msg, level=level)` (строка 131),
    а при `ImportError` — `send_telegram_alert(...)` (строка 135).

    Возвращает None; `ALERTS` тут НЕ очищается — это делает `get_alerts()`.
    Причуда: фильтр на входе молча отбрасывает `None` и пустые список/кортеж
    (строки 114–119), поэтому «алерт не дошёл» и «алерт отфильтрован» снаружи
    неразличимы. Отправка обёрнута только в `except ImportError` — любая другая
    ошибка push (сеть, таймаут, HTTP-код) пробросится наружу, хотя запись
    в память и лог к этому моменту уже сделана.
    """
    # Защита: если передан список/None — фильтруем
    if msg is None or (isinstance(msg, (list, tuple)) and len(msg) == 0):
        return
    if isinstance(msg, (list, tuple)):
        msg = ' '.join(str(m) for m in msg if m)
        if not msg:
            return
    msg = str(msg)
    ts = datetime.now(UTC).strftime('%H:%M:%S')
    entry = f'[{ts}] [{level}] {msg}'
    ALERTS.append(entry)
    # ALERTS_LOG растёт отдельно от events.log: без явной ротации здесь он
    # не ротируется никогда (24 МБ при лимите 50 и путь в никуда).
    try:
        _rotate_if_needed(ALERTS_LOG)
    except Exception as e:
        print(f'⚠️ alerts rotation error: {e}', file=__import__('sys').stderr, flush=True)
    with open(ALERTS_LOG, 'a') as f:
        f.write(f'[{datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")}] {entry}\n')
    log_event(f'⚠️ {level}: {msg}')
    if level in ('STOP', 'TP', 'ENTRY', 'CONFLUENCE'):
        # Пробуем push-уведомления (ntfy → Telegram fallback)
        try:
            from .push_notifier import send_push
            send_push(msg, level=level)
        except ImportError:
            # Если модуль push_notifier не установлен — используем чистый Telegram
            emoji = '\U0001F6D1' if level == 'STOP' else ('\U0001F3AF' if level == 'TP' else ('\U0001F4CC' if level == 'ENTRY' else '🔥'))
            send_telegram_alert(f'{emoji} {msg}', level=level)


def get_alerts():
    """Отдаёт накопленные алерты и очищает буфер в памяти.

    Возвращает `list[str]` — копию `ALERTS` (не ссылку на внутренний список),
    после чего глобальный `ALERTS` пересоздаётся пустым. Операция
    «прочитать и обнулить» не атомарна: между `list(ALERTS)` и сбросом другой
    поток, вызвавший `add_alert`, потеряет свой алерт — блокировки в коде нет.

    Файл `ALERTS_LOG` не трогается: очищается только память, поэтому после
    чтения история остаётся на диске, а повторный `get_alerts()` вернёт `[]`.
    """
    global ALERTS
    out = list(ALERTS)
    ALERTS = []
    return out


def _is_duplicate(msg, level="INFO"):
    """Двухуровневая проверка дубликата.

    Уровень 1: (level, symbol) — категорийный кулдаун.
    Уровень 2: normalized hash — сообщение без цифр.
    """
    try:
        if os.path.exists(ALERT_DEDUP_FILE):
            with open(ALERT_DEDUP_FILE) as f:
                dedup = json.load(f)
        else:
            dedup = {}

        now = time.time()
        sym = _extract_symbol(msg)
        cooldown = CATEGORY_COOLDOWN.get(level, 120)

        # Очистка старых записей
        dedup = {k: v for k, v in dedup.items() if now - v < max(ALERT_DEDUP_TTL, cooldown)}

        # Уровень 0: persistent SQLite-дедупликация (выживает рестарты)
        if sym and level in ('STOP', 'TP', 'ENTRY'):
            db_key = f"{level}:{sym}:{_normalize_msg(msg)[:40]}"
            if not db.should_alert(db_key, cooldown):
                return True

        # Уровень 1: категорийный кулдаун по символу
        if sym:
            cat_key = f"cat:{level}:{sym}"
            if cat_key in dedup and (now - dedup[cat_key]) < cooldown:
                return True
            dedup[cat_key] = now

        # Уровень 2: нормализованный хеш
        norm = _normalize_msg(msg)
        norm_key = hashlib.md5(norm.encode()).hexdigest()
        if norm_key in dedup and (now - dedup[norm_key]) < ALERT_DEDUP_TTL:
            return True
        dedup[norm_key] = now

        safe_json_write(str(ALERT_DEDUP_FILE), dedup)
        return False
    except Exception:
        return False


def send_telegram_alert(msg, level="INFO"):
    """Отправить алерт в Telegram с дедупликацией."""
    if not isinstance(msg, str):
        msg = str(msg)
    # Проверить, разрешены ли Telegram-алерты в конфиге
    try:
        from .config import Config
        cfg = Config()
        if not cfg.alerts.get('telegram_enabled', False):
            return  # молча — алерты выключены
    except Exception:
        pass  # если конфиг не читается — шлём (fail-open)
    if _is_duplicate(msg, level):
        log_event(f'🔇 Дедупликация [{level}]: пропущен алерт')
        return
    try:
        r = safe_run(
            [HERMES_BIN, 'send', '--to', 'telegram:-1004317245467:42', msg],
            timeout=15
        )
        if r.returncode != 0:
            log_event(f'⚠️ Telegram send failed (rc={r.returncode}): {r.stderr.strip()[:200]}')
    except subprocess.TimeoutExpired:
        log_event('⚠️ Telegram send timeout (15s)')
    except FileNotFoundError:
        log_event('⚠️ Telegram send failed: hermes binary not found')
    except Exception as e:
        log_event(f'⚠️ Telegram send error: {e}')
