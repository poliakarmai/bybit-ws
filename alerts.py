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
import threading
import time
from datetime import UTC, datetime

from .constants import (
    ALERT_DEDUP_FILE,
    ALERT_DEDUP_TTL,
    ALERTS,
    ALERTS_LOG,
    DATA_DIR,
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

# ── Дайджест CONFLUENCE ──────────────────────────────────────────────────────
# CONFLUENCE 3/3 приходит пачкой на весь топ-лист (8–10 символов × N циклов),
# а кулдаун 30 мин работает ПО СИМВОЛУ, поэтому один вечер давал ~70 сообщений/час.
# Теперь события копятся здесь и уходят одним сообщением раз в интервал.
# IN_MEMORY-буфер не годится: рестарт теряет накопленное — пишем в файл.
CONFLUENCE_DIGEST_FILE = os.path.join(DATA_DIR, 'confluence_pending.json')
CONFLUENCE_DIGEST_INTERVAL = int(os.environ.get('CONFLUENCE_DIGEST_INTERVAL', '3600'))
_confluence_lock = threading.Lock()


def _extract_symbol(msg):
    """Извлечь символ из сообщения (напр. 'SOLUSDT', 'BTCUSDT').

    Нижняя граница намеренно 4: этот экстрактор кормит категорийный кулдаун
    денежных уровней (STOP/TP/ENTRY), и ослабление до 2 включило бы подавление
    повторного стоп-алерта по BTC/ETH/SOL в течение 10 минут. Пропущенный
    трёхбуквенный символ = лишний алерт (fail-open, безопасно); подавленный
    повторный стоп = потеря сигнала. Для дайджеста есть `_extract_symbol_any`.
    """
    m = re.search(r'\b([A-Z0-9]{4,12}USDT)\b', msg)
    return m.group(1) if m else None


def _extract_symbol_any(msg):
    """Символ любой длины базы — только для сборки дайджеста CONFLUENCE.

    Дайджест ничего не подавляет (он и есть анти-спам), поэтому трёхбуквенные
    BTC/ETH/SOL здесь нужны: с `_extract_symbol` они бы просто выпали из сводки.
    """
    m = re.search(r'\b([A-Z0-9]{2,12}USDT)\b', msg)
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


def _confluence_digest_state():
    """Прочитать состояние дайджеста: {'pending': [...], 'last_sent': epoch}."""
    try:
        with open(CONFLUENCE_DIGEST_FILE) as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError('not a dict')
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        state = {}
    state.setdefault('pending', [])
    state.setdefault('last_sent', 0.0)
    return state


def _confluence_digest_write(state):
    safe_json_write(str(CONFLUENCE_DIGEST_FILE), state)


def queue_confluence(msg):
    """Положить событие CONFLUENCE в буфер дайджеста (без отправки).

    Зачем: конфлюенс 3/3 сыплется пачкой на весь топ-лист, а кулдаун
    в `CATEGORY_COOLDOWN` работает по символу — в чат уходило до 70 сообщений
    в час. Буфер на диске, а не в памяти: рестарт не должен съедать накопленное.
    """
    with _confluence_lock:
        state = _confluence_digest_state()
        state['pending'].append({'ts': time.time(), 'msg': str(msg)})
        _confluence_digest_write(state)


def _confluence_digest_text(pending):
    """Собрать одно сообщение из накопленных событий (агрегация по символу)."""
    rows = {}
    for item in pending:
        msg = item.get('msg', '')
        sym = _extract_symbol_any(msg)
        if not sym:
            continue
        direction = 'SHORT' if ' SHORT' in msg else 'LONG'
        m = re.search(r'score=(\d+)/(\d+)', msg)
        score, max_score = (int(m.group(1)), int(m.group(2))) if m else (None, None)
        key = (sym, direction)
        row = rows.setdefault(key, {'n': 0, 'score': None, 'max': max_score})
        row['n'] += 1
        if score is not None and (row['score'] is None or score > row['score']):
            row['score'] = score
            row['max'] = max_score

    if not rows:
        return None

    ordered = sorted(rows.items(), key=lambda kv: (-(kv[1]['score'] or 0), -kv[1]['n']))
    lines = []
    for (sym, direction), row in ordered[:12]:
        score_txt = f"{row['score']}/{row['max']}" if row['score'] is not None else '—'
        times = f' ×{row["n"]}' if row['n'] > 1 else ''
        lines.append(f'{sym} {direction} · {score_txt}{times}')
    more = len(ordered) - 12
    if more > 0:
        lines.append(f'… и ещё {more}')

    period_h = CONFLUENCE_DIGEST_INTERVAL / 3600
    head = f'🔥 STRONG CONFLUENCE D+W+M — дайджест за {period_h:g}ч'
    tail = '_события копятся и уходят одним сообщением; порог 3/3 по D+W+M_'
    return '\n'.join([head, *lines, tail])


def flush_confluence_digest(force=False):
    """Отправить накопленный дайджест, если истёк интервал.

    Возвращает отправленный текст или None. Пустой буфер → None без отправки.
    `force=True` — не ждать интервала (ручная проверка/тест).
    Пишет напрямую в `send_push`/`send_telegram_alert`, а НЕ через `add_alert`:
    иначе событие снова попадёт в буфер и дайджест будет сам себя кормить.
    """
    with _confluence_lock:
        state = _confluence_digest_state()
        pending = state.get('pending') or []
        if not pending:
            return None
        if not force and (time.time() - float(state.get('last_sent') or 0)) < CONFLUENCE_DIGEST_INTERVAL:
            return None
        text = _confluence_digest_text(pending)
        # Буфер чистим ДО отправки: сбой сети не должен превращать дайджест
        # в вечно растущую очередь, которую потом не отправить одним сообщением.
        state['pending'] = []
        state['last_sent'] = time.time()
        _confluence_digest_write(state)

    if not text:
        return None

    ALERTS.append(f'[{datetime.now(UTC).strftime("%H:%M:%S")}] [CONFLUENCE] {text}')
    with open(ALERTS_LOG, 'a') as f:
        f.write(f'[{datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")}] '
                f'[{datetime.now(UTC).strftime("%H:%M:%S")}] [CONFLUENCE] {text}\n')
    log_event(f'📬 CONFLUENCE дайджест: {len(pending)} событий')
    try:
        from .push_notifier import send_push
        send_push(text, level='CONFLUENCE')
    except ImportError:
        send_telegram_alert(f'🔥 {text}', level='CONFLUENCE')
    return text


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
    if level == 'CONFLUENCE':
        # Не отправляем сразу: событие идёт в дайджест (см. flush_confluence_digest).
        try:
            queue_confluence(msg)
        except Exception as e:
            log_event(f'⚠️ confluence queue error: {e}')
        return
    if level in ('STOP', 'TP', 'ENTRY'):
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
