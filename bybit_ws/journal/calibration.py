"""Журнал калибровки прогнозов: JSONL-append + резолв исходов + Brier.

Зачем: гейт и стратегия дают `p_win` — число, которое до сих пор никто не
проверял. Без журнала «уверенность 0.55» остаётся мнением; с журналом она
становится Brier-оценкой, а `resolved_calls` из отчёта кормит Kelly-кап гейта
(до 20 резолвов Kelly выключен — см. `bybit_ws/gate.py`).

Контракты:
  * `record_call` идемпотентен по `call_id` — повтор не дублирует строку;
  * `resolve_calls` смотрит только бары ПОСЛЕ даты вызова: стоп раньше цели =
    loss, цель раньше стопа = win, оба в одном баре = loss (порядок внутри бара
    неизвестен, берём консервативно), ни одного за горизонт = expired;
  * резолв идемпотентен: поле `outcome` пишется один раз;
  * Brier = mean((p_win − outcome)²) только по win/loss: expired и open не
    входят (у них нет наблюдаемой 0/1);
  * при N<20 отчёт помечен «калибровка недостоверна».

Хранилище — `$DATA_DIR/journal/calls.jsonl`, путь берётся из
`bybit_ws.constants.DATA_DIR` (не хардкод домашней папки).

CLI:
    python3 -m bybit_ws.journal.calibration report   # JSON в stdout
    python3 -m bybit_ws.journal.calibration resolve  # через api.fetch_kline
"""
import fcntl
import json
import os
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bybit_ws.constants import DATA_DIR

JOURNAL_SUBDIR = 'journal'
JOURNAL_FILE = 'calls.jsonl'
HORIZON_DAYS = 30
MIN_FOR_CONFIDENCE = 20
FIELDS = ('call_id', 'ts', 'symbol', 'side', 'entry', 'stop', 'target',
          'p_win', 'gate_verdict', 'qty')


def _journal_path():
    """Путь к JSONL журнала (Path; родитель создаётся лениво при записи)."""
    return Path(DATA_DIR) / JOURNAL_SUBDIR / JOURNAL_FILE


def _load_calls(path=None):
    """Прочитать журнал; битые строки пропускаются, а не роняют отчёт."""
    path = path or _journal_path()
    if not os.path.exists(path):
        return []
    calls = []
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                calls.append(row)
    return calls


def _write_calls(calls, path=None):
    """Перезаписать журнал целиком (атомарно: tmp + os.replace)."""
    path = path or _journal_path()
    os.makedirs(os.path.dirname(str(path)) or '.', exist_ok=True)
    tmp = f'{path}.tmp.{os.getpid()}'
    with open(tmp, 'w', encoding='utf-8') as f:
        for row in calls:
            f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + '\n')
    os.replace(tmp, path)


@contextmanager
def _journal_lock():
    """Эксклюзивный лок журнала на время read-modify-write.

    Без него `record_call` (append) и `resolve_calls` (полная перезапись через
    os.replace) теряют строки, записанные между чтением и заменой файла, а
    проверка идемпотентности по call_id становится check-then-act.
    """
    path = _journal_path()
    os.makedirs(os.path.dirname(str(path)) or '.', exist_ok=True)
    lock_path = f'{path}.lock'
    fh = open(lock_path, 'a+', encoding='utf-8')
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def record_call(call):
    """Дописать прогноз в журнал. Возвращает путь к файлу.

    Идемпотентность по `call_id`: если такой id уже есть, строка не
    дублируется. Отсутствующий `call_id` генерируется (uuid4 hex).
    Поля не из FIELDS сохраняются как есть — расширяемость без миграции.
    """
    row = {k: call.get(k) for k in FIELDS}
    row['call_id'] = str(call.get('call_id') or uuid.uuid4().hex)
    row['ts'] = call.get('ts') or datetime.now(timezone.utc).isoformat(timespec='seconds')
    for key, val in call.items():
        if key not in row:
            row[key] = val

    path = _journal_path()
    with _journal_lock():
        existing = _load_calls(path)
        if any(c.get('call_id') == row['call_id'] for c in existing):
            return path
        os.makedirs(os.path.dirname(str(path)) or '.', exist_ok=True)
        with open(path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + '\n')
    return path


def _parse_date(value):
    """ISO-дата/датавремя → aware datetime в UTC; None при мусоре.

    Всё приводится к UTC: naive-ts (пишет сам журнал) и ts с «+00:00» из
    внешних источников должны резолвиться одинаково — иначе сравнение aware с
    naive падает TypeError и вызов навсегда остаётся open.
    """
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _outcome_for(call, bars, horizon_days):
    """Исход одного вызова по барам после даты вызова.

    Returns:
        (outcome, resolved_on, exit_price) или (None, None, None), если
        горизонт ещё не истёк (вызов остаётся open и не пере-резолвится).
    """
    called_at = _parse_date(call.get('ts'))
    if called_at is None:
        return None, None, None
    horizon_end = called_at + timedelta(days=horizon_days)

    side = str(call.get('side') or 'long').lower()
    try:
        stop = float(call['stop'])
        target = float(call['target'])
    except (KeyError, TypeError, ValueError):
        return None, None, None

    last_in_window = None
    for bar in bars:
        try:
            bar_date, _open, high, low, close = bar[0], bar[1], bar[2], bar[3], bar[4]
        except (TypeError, IndexError, ValueError):
            continue
        ts = _parse_date(bar_date)
        if ts is None or ts <= called_at:   # только бары ПОСЛЕ вызова
            continue
        if ts > horizon_end:
            break
        last_in_window = (ts, float(close))

        if side == 'short':
            hit_stop = float(high) >= stop
            hit_target = float(low) <= target
        else:
            hit_stop = float(low) <= stop
            hit_target = float(high) >= target

        if hit_stop and hit_target:
            # порядок внутри бара неизвестен → консервативно в пользу loss
            return 'loss', bar_date, stop
        if hit_stop:
            return 'loss', bar_date, stop
        if hit_target:
            return 'win', bar_date, target

    if last_in_window is None:
        return None, None, None   # ни одного бара в окне — ещё не время
    if datetime.now(timezone.utc) < horizon_end:
        return None, None, None   # горизонт не истёк: может ещё отработать
    # горизонт закрыт без стопа и цели → expired, фиксируем по закрытию
    return 'expired', last_in_window[0].isoformat(), last_in_window[1]


def resolve_calls(bars_fn, horizon_days=HORIZON_DAYS):
    """Разметить исходы вызовов по барам `bars_fn(symbol)`.

    Args:
        bars_fn: callable, symbol → [(iso_date, open, high, low, close), ...].
            Передаётся снаружи: для тестов — фейк, в проде — api.
        horizon_days: сколько дней ждём цель/стоп, дальше expired.

    Returns:
        dict: {'resolved': int, 'wins': int, 'losses': int,
        'expired': int, 'skipped': int, 'bars_failed': [symbol]}
    """
    path = _journal_path()
    bars_cache = {}
    failed = set()
    errors = []
    stats = {'resolved': 0, 'wins': 0, 'losses': 0, 'expired': 0, 'skipped': 0,
             'bars_failed': []}
    changed = False

    with _journal_lock():
        calls = _load_calls(path)
        for call in calls:
            if call.get('outcome'):      # уже резолвнут — второй раз не трогаем
                stats['skipped'] += 1
                continue
            symbol = call.get('symbol')
            if symbol not in bars_cache:
                try:
                    bars_cache[symbol] = list(bars_fn(symbol) or [])
                except Exception as e:
                    bars_cache[symbol] = []
                    failed.add(symbol)
                    errors.append(f'{symbol}: bars_fn {type(e).__name__}: {e}')
            bars = bars_cache[symbol]
            if not bars:
                stats['skipped'] += 1
                continue
            try:
                outcome, resolved_on, exit_price = _outcome_for(call, bars, horizon_days)
            except Exception as e:
                # молча не глотаем: unresolvable вызов должен быть видно в отчёте,
                # иначе журнал тихо не набирает 20 резолвов и Kelly не включается
                stats['skipped'] += 1
                errors.append(f"{call.get('call_id') or symbol}: resolve {type(e).__name__}: {e}")
                continue
            if outcome is None:
                stats['skipped'] += 1
                continue
            call['outcome'] = outcome
            call['resolved_on'] = resolved_on
            call['exit_price'] = exit_price
            stats['resolved'] += 1
            outcome_key = ('wins' if outcome == 'win'
                           else 'losses' if outcome == 'loss' else 'expired')
            stats[outcome_key] += 1
            changed = True

        if changed:
            _write_calls(calls, path)
    stats['bars_failed'] = sorted(failed)
    stats['errors'] = errors
    return stats


def report(calls):
    """Сводка калибровки по списку вызовов.

    Args:
        calls: список записей журнала (можно передать подмножество/синтетику).

    Returns:
        dict: resolved, open, expired, hit_rate, brier, loss_streak,
        n_for_confidence и warning «калибровка недостоверна: N<20» при N<20.
    """
    calls = list(calls or [])
    wins = [c for c in calls if c.get('outcome') == 'win']
    losses = [c for c in calls if c.get('outcome') == 'loss']
    expired = [c for c in calls if c.get('outcome') == 'expired']
    open_calls = [c for c in calls if not c.get('outcome')]
    scored = wins + losses                      # Brier только по 0/1
    n = len(scored)

    brier = None
    if n:
        total = 0.0
        for call in scored:
            try:
                p = float(call.get('p_win'))
            except (TypeError, ValueError):
                p = 0.5     # неизвестная уверенность — нейтральная
            outcome = 1.0 if call.get('outcome') == 'win' else 0.0
            total += (p - outcome) ** 2
        brier = total / n

    hit_rate = len(wins) / n if n else None

    # loss_streak — по resolved_on от свежих к старым
    def _key(call):
        return str(call.get('resolved_on') or '')
    ordered = sorted(scored, key=_key, reverse=True)
    loss_streak = 0
    for call in ordered:
        if call.get('outcome') == 'loss':
            loss_streak += 1
        else:
            break

    out = {
        'resolved': n,
        'wins': len(wins),
        'losses': len(losses),
        'expired': len(expired),
        'open': len(open_calls),
        'hit_rate': hit_rate,
        'brier': brier,
        'loss_streak': loss_streak,
        'n_for_confidence': n,
        'min_for_confidence': MIN_FOR_CONFIDENCE,
        'calibrated': n >= MIN_FOR_CONFIDENCE,
    }
    if n < MIN_FOR_CONFIDENCE:
        out['warning'] = (f'калибровка недостоверна: N<20 '
                          f"(N={n}) — p_win не оценка, а шум")
    return out


def resolved_calls_count() -> int:
    """Сколько входов уже резолвнуто (win+loss) — вход в Kelly-кап гейта.

    Returns:
        int: число резолвнутых вызовов; 0 при пустом или битом журнале.
    """
    try:
        return int(report(_load_calls()).get('resolved') or 0)
    except Exception:
        return 0


def _api_bars_fn():
    """bars_fn для прода: api.fetch_kline, если он есть.

    Хелпер специально не дописывается в api: журнал не должен расширять
    поверхность торгового модуля. Нет функции — понятная ошибка, не трейсбек.
    """
    raise_msg = ('нет api.fetch_kline — CLI resolve не может получить бары. '
                 'Передайте bars_fn снаружи (resolve_calls(bars_fn=...)) '
                 'или добавьте api.fetch_kline.')
    try:
        from bybit_ws import api
    except Exception as e:
        # api тянет торговые зависимости (filelock и пр.): CLI журнала не должен
        # падать трейсбеком, если их нет в окружении
        raise RuntimeError(f'{raise_msg} (api не импортируется: {e})') from e
    fetch = getattr(api, 'fetch_kline', None)
    if fetch is None:
        raise RuntimeError(raise_msg)

    def bars_fn(symbol):
        raw = fetch(symbol, interval='D', limit=200) or []
        rows = []
        for item in raw:
            # Bybit kline: [start_ms, open, high, low, close, volume, turnover]
            if isinstance(item, (list, tuple)) and len(item) >= 5:
                try:
                    ts = datetime.fromtimestamp(int(item[0]) / 1000, tz=timezone.utc)
                except (TypeError, ValueError, OSError):
                    continue
                rows.append((ts.isoformat(), item[1], item[2], item[3], item[4]))
        rows.sort(key=lambda r: r[0])
        return rows

    return bars_fn


def main(argv=None):
    """CLI: `report` печатает JSON отчёта, `resolve` размечает исходы."""
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else 'report'

    if cmd == 'report':
        rep = report(_load_calls())
        sys.stdout.write(json.dumps(rep, ensure_ascii=False) + '\n')
        return 0

    if cmd == 'resolve':
        try:
            bars_fn = _api_bars_fn()
        except RuntimeError as e:
            sys.stderr.write(f'{e}\n')
            return 1
        horizon = HORIZON_DAYS
        for i, arg in enumerate(argv):
            if arg == '--horizon-days' and i + 1 < len(argv):
                try:
                    horizon = int(argv[i + 1])
                except ValueError:
                    pass
        try:
            stats = resolve_calls(bars_fn, horizon_days=horizon)
        except Exception as e:
            sys.stderr.write(f'resolve упал: {type(e).__name__}: {e}\n')
            return 1
        sys.stdout.write(json.dumps(stats, ensure_ascii=False) + '\n')
        return 0

    sys.stderr.write('usage: python3 -m bybit_ws.journal.calibration '
                     '[report|resolve]\n')
    return 2


if __name__ == '__main__':
    sys.exit(main())