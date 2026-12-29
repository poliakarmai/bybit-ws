"""Безопасность переключения unit на releases: no-op publish, retention, порядок deploy.

Условия Петра (вердикт 29.12.2026, CONDITIONAL) перед переводом unit на
`~/bybit-ws-releases/current`:

  1. publish при target == current — no-op: exit 0, «уже опубликован», каталог
     релиза не перезаписывается (иначе файлы меняются под живым процессом).
  2. retention: старые релизы удаляются, остаётся N самых свежих + current.
  3. deploy.sh: publish ДО рестарта (иначе рестарт поднимает старый релиз, а
     publish переключает current уже после); сбой publish деплой не отменяет.
  4. deploy.sh: чек cwd процесса (`/proc/<pid>/cwd` vs `current`) после рестарта.
  5. Никакого `rm -rf "$target"` до проверки target == current.

Все прогоны — в tmp (`BYBIT_REPO`, `BYBIT_RELEASES_DIR`, `BYBIT_NO_RESTART=1`):
боевые пути и systemctl не трогаются.
"""

import os
import re
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts' / 'releases.sh'
DEPLOY = ROOT / 'deploy.sh'

GIT_ENV = {
    'GIT_AUTHOR_NAME': 'test',
    'GIT_AUTHOR_EMAIL': 'test@example.invalid',
    'GIT_COMMITTER_NAME': 'test',
    'GIT_COMMITTER_EMAIL': 'test@example.invalid',
    'GIT_CONFIG_GLOBAL': '/dev/null',
    'GIT_CONFIG_SYSTEM': '/dev/null',
}


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    res = subprocess.run(
        ['git', '-C', str(repo), *args],
        capture_output=True, text=True, env=env, check=True,
    )
    return res.stdout.strip()


def _write(path: Path, text: str) -> None:
    path.write_text(text, encoding='utf-8')


def _make_repo(base: Path) -> tuple:
    """tmp-репо с одним коммитом + env для scripts/releases.sh (tmp-пути)."""
    repo = base / 'repo'
    releases = base / 'releases'
    repo.mkdir()
    (repo / 'bybit_ws').mkdir()
    _git(repo, 'init', '-q')
    _write(repo / 'hello.py', 'VALUE = 1\n')
    _write(repo / 'main_async.py', 'def run():\n    return 1\n')
    (repo / 'bybit_ws' / 'main_async.py').symlink_to('../main_async.py')
    _write(repo / 'requirements.lock', '# lock\nrequests==2.0.0\n')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-q', '-m', 'first')
    env = {
        **os.environ,
        'BYBIT_REPO': str(repo),
        'BYBIT_RELEASES_DIR': str(releases),
        'BYBIT_NO_RESTART': '1',
    }
    return repo, releases, env


def _run(env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ['bash', str(SCRIPT), *args],
        capture_output=True, text=True, env=env, check=False,
    )


def _commit(repo: Path, text: str) -> str:
    _write(repo / 'hello.py', text)
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-q', '-m', f'change {text.strip()}')
    return _git(repo, 'rev-parse', '--short', 'HEAD')


def _fake_releases(releases: Path, count: int, base_ts: float) -> list:
    """count «старых» каталогов релизов с возрастающим mtime (свежие — в конце)."""
    releases.mkdir(parents=True, exist_ok=True)
    names = []
    for i in range(count):
        name = f'old{i:04d}'
        d = releases / name
        d.mkdir()
        _write(d / 'requirements.lock', '# lock\n')
        ts = base_ts - 10_000 + i * 10
        os.utime(d, (ts, ts))
        names.append(name)
    return names


def _release_names(releases: Path) -> list:
    """Имена каталогов релизов (без симлинка current и скрытых)."""
    return sorted(
        p.name for p in releases.iterdir()
        if p.is_dir() and not p.is_symlink() and not p.name.startswith('.')
    )


@pytest.fixture()
def env_setup(tmp_path):
    return _make_repo(tmp_path)


# ── п.1: publish при target == current — no-op ─────────────────────────────
def test_publish_noop_when_target_is_current(env_setup):
    """Повторный publish того же коммита: exit 0, «уже опубликован», файлы не тронуты."""
    repo, releases, env = env_setup
    sha = _git(repo, 'rev-parse', '--short', 'HEAD')
    assert _run(env, 'publish').returncode == 0

    target = releases / sha
    marker = target / 'LIVE_MARKER'
    _write(marker, 'живой процесс читает это\n')
    file_before = (target / 'hello.py').stat().st_mtime_ns
    content_before = (target / 'hello.py').read_text(encoding='utf-8')
    dir_before = target.stat().st_mtime_ns
    cur_before = os.readlink(releases / 'current')

    res = _run(env, 'publish')
    assert res.returncode == 0, res.stderr + res.stdout
    assert 'уже опубликован' in res.stdout, res.stdout
    assert target.is_dir() and marker.exists(), 'каталог релиза перезаписан под живым процессом'
    assert target.stat().st_mtime_ns == dir_before, 'mtime каталога релиза изменился'
    assert (target / 'hello.py').stat().st_mtime_ns == file_before
    assert (target / 'hello.py').read_text(encoding='utf-8') == content_before
    assert os.readlink(releases / 'current') == cur_before


def _ensure_publish_ok(text: str, rel_index: int) -> None:
    """Проверка порядка строк в тексте: нужные маркеры должны существовать."""
    assert rel_index >= 0, text[:80]


def test_publish_removes_target_only_after_noop_check():
    """`rm -rf "$target"` не выполняется до проверки target == current."""
    text = SCRIPT.read_text(encoding='utf-8')
    assert 'уже опубликован' in text, 'в publish нет no-op ветки для target == current'
    noop = text.index('уже опубликован')
    rm_target = text.index('rm -rf "$target"')
    _ensure_publish_ok(text, rm_target)
    assert noop < rm_target, 'rm -rf "$target" стоит раньше проверки target == current'


# ── п.2: retention ─────────────────────────────────────────────────────────
def test_publish_prunes_old_releases_to_retention(env_setup):
    """7 релизов → после publish остаётся RETENTION=5 самых свежих (current сохранён)."""
    repo, releases, env = env_setup
    olds = _fake_releases(releases, 6, time.time())
    sha = _git(repo, 'rev-parse', '--short', 'HEAD')

    res = _run(env, 'publish')
    assert res.returncode == 0, res.stderr + res.stdout

    dirs = _release_names(releases)
    assert len(dirs) == 5, f'ожидалось 5 релизов (RETENTION), получено {len(dirs)}: {dirs}'
    assert sha in dirs, 'новый релиз удалён prune-ом'
    assert os.readlink(releases / 'current') == str(releases / sha)
    assert (releases / sha).is_dir()
    # самые старые удалены, самые свежие из старых — оставлены
    assert olds[0] not in dirs and olds[1] not in dirs, f'старые релизы не удалены: {dirs}'
    assert olds[-1] in dirs, f'свежий старый релиз удалён: {dirs}'
    assert 'удалён старый релиз' in res.stdout, res.stdout


def test_publish_retention_env_override(env_setup):
    """BYBIT_RELEASE_RETENTION переопределяет глубину хранения."""
    repo, releases, env = env_setup
    _fake_releases(releases, 4, time.time())
    env = {**env, 'BYBIT_RELEASE_RETENTION': '2'}
    sha = _git(repo, 'rev-parse', '--short', 'HEAD')

    res = _run(env, 'publish')
    assert res.returncode == 0, res.stderr + res.stdout
    dirs = _release_names(releases)
    assert dirs == sorted(['old0003', sha]), dirs


def test_publish_never_prunes_current(env_setup):
    """current не удаляется, даже если не попадает в N самых свежих."""
    _repo, releases, env = env_setup
    olds = _fake_releases(releases, 8, time.time())
    os.symlink(releases / olds[0], releases / 'current')  # current — самый старый
    assert (releases / 'current').is_symlink()
    # Прямой вызов _prune_releases: после publish current уже указывает на новый
    # релиз, а здесь нужен именно случай «current старее всех».
    res = subprocess.run(
        ['bash', '-c', '. "$1" "${@:2}"; _prune_releases', '_', str(SCRIPT), 'list'],
        capture_output=True, text=True, env=env, check=False,
    )
    assert res.returncode == 0, res.stderr + res.stdout

    dirs = _release_names(releases)
    assert len(dirs) == 6, f'current обязан выжить сверх RETENTION: {dirs}'
    assert olds[0] in dirs, 'current-релиз удалён prune-ом'
    assert olds[1] not in dirs and olds[2] not in dirs, f'старые не-current релизы не удалены: {dirs}'
    assert olds[-1] in dirs, f'свежий релиз удалён: {dirs}'


# ── п.3: порядок в deploy.sh ───────────────────────────────────────────────
def test_deploy_publishes_before_restart():
    """publish идёт ДО `systemctl --user stop` (иначе рестарт поднимет старый релиз)."""
    text = DEPLOY.read_text(encoding='utf-8')
    assert 'releases.sh" publish' in text, 'в deploy.sh нет вызова scripts/releases.sh publish'
    publish_idx = text.index('releases.sh" publish')
    stop_idx = text.index('systemctl --user stop')
    assert publish_idx < stop_idx, 'publish стоит после рестарта — current переключится слишком поздно'

    # сбой publish не отменяет деплой
    publish_block = text[publish_idx:publish_idx + 400]
    assert '|| echo' in publish_block, 'сбой publish отменит деплой'
    assert '--from' in publish_block and 'rev-parse HEAD' in publish_block


# ── п.4: чек cwd процесса в canary ─────────────────────────────────────────
def test_deploy_checks_process_cwd_against_current():
    """Check 9: `/proc/<pid>/cwd` процесса сверяется с `current`, mismatch → exit 1."""
    text = DEPLOY.read_text(encoding='utf-8')
    lines = text.splitlines()
    cwd_lines = [
        i for i, line in enumerate(lines)
        if 'readlink' in line and '/proc/' in line and 'cwd' in line
    ]
    assert cwd_lines, 'в deploy.sh нет чека cwd процесса через /proc/<pid>/cwd'

    # после рестарта (в canary)
    restart_idx = text.index('systemctl --user start')
    assert cwd_lines[0] > text[:restart_idx].count('\n'), 'чек cwd стоит до рестарта'

    tail = '\n'.join(lines[cwd_lines[0]:])
    assert 'Check 9' in tail, 'чек cwd не оформлен как Check 9'
    assert 'current' in tail, 'cwd не сравнивается с current'
    assert 'exit 1' in tail, 'несовпадение cwd и current не валит деплой'

    # при unit ещё на ~/bybit-ws (WorkingDirectory без bybit-ws-releases) — soft-warn
    assert re.search(r'WorkingDirectory', text), 'нет проверки WorkingDirectory юнита'
    assert 'bybit-ws-releases' in tail, 'нет различения строгого и мягкого режима'
    assert '⚠️ Check 9' in tail, 'нет информационного (не фатального) варианта Check 9'


# ── doctor: pid_cwd / current_matches_process ──────────────────────────────
def test_doctor_reports_process_cwd(env_setup):
    _repo, _releases, env = env_setup
    assert _run(env, 'publish').returncode == 0

    res = _run(env, 'doctor')
    assert res.returncode == 0, res.stderr + res.stdout
    assert 'pid_cwd:' in res.stdout, res.stdout
    assert 'current_matches_process:' in res.stdout, res.stdout
    assert re.search(r'current_matches_process: (yes|no)', res.stdout), res.stdout
