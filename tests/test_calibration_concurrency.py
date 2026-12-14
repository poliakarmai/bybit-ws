"""Конкурентная запись в журнал калибровки (находка ревью №4).

Проверяем целевой эффект `_journal_lock`: N параллельных процессов, каждый
пишет свой вызов → в файле ровно N строк, ничего не потеряно; и N процессов
с одним `call_id` → ровно 1 строка (идемпотентность под локом, а не check-then-act).

Запуск:
    cd /home/openclaw/bybit-ws && python3 -m pytest tests/test_calibration_concurrency.py -q
"""
import multiprocessing as mp
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _writer(home: str, call_id: str, symbol: str) -> None:
    """Дочерний процесс: записать один вызов в журнал под своим HOME."""
    os.environ['HOME'] = home
    os.environ.setdefault('BYBIT_LOG_SILENT', '1')
    from bybit_ws.journal import calibration
    calibration.record_call({
        'call_id': call_id, 'symbol': symbol, 'side': 'long',
        'entry': 1.0, 'stop': 0.9, 'target': 1.3,
        'p_win': 0.5, 'gate_verdict': 'GO', 'qty': 1.0,
    })


def _run(home: str, jobs: list[tuple[str, str]]) -> None:
    ctx = mp.get_context('spawn')
    procs = [ctx.Process(target=_writer, args=(home, cid, sym)) for cid, sym in jobs]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0, f'писатель упал: exitcode={p.exitcode}'


def _journal_lines(home: str) -> list[str]:
    path = os.path.join(home, '.local', 'share', 'bybit-ws', 'journal', 'calls.jsonl')
    if not os.path.exists(path):
        return []
    with open(path, encoding='utf-8') as f:
        return [line for line in f.read().splitlines() if line.strip()]


def test_parallel_writers_do_not_lose_lines(tmp_path):
    """8 процессов, 8 разных call_id → ровно 8 строк."""
    home = str(tmp_path)
    jobs = [(f'call-{i}', 'SOLUSDT') for i in range(8)]
    _run(home, jobs)
    lines = _journal_lines(home)
    assert len(lines) == 8, f'потеряны записи: {len(lines)} из 8'


def test_parallel_same_call_id_writes_once(tmp_path):
    """8 процессов с одним call_id → ровно одна строка (лок, не check-then-act)."""
    home = str(tmp_path)
    jobs = [('same-call-id', 'SOLUSDT') for _ in range(8)]
    _run(home, jobs)
    lines = _journal_lines(home)
    assert len(lines) == 1, f'дубли под локом: {len(lines)} строк вместо 1'
