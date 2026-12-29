"""scripts/releases.sh: publish (git archive → ~/bybit-ws-releases/<sha>) + current + rollback.

Все прогоны — в tmp: `BYBIT_REPO` и `BYBIT_RELEASES_DIR` указывают на временные
каталоги, рестарт сервиса выключен (`BYBIT_NO_RESTART=1`) — боевые пути и systemctl
не трогаются.

Контракт:
  * publish раскладывает код коммита в releases/<short_sha> и атомарно переводит на него
    симлинк current; грязное дерево → exit 2 без изменений;
  * симлинки репо (bybit_ws/* -> ../*.py) сохраняются в релизе;
  * rollback без аргумента возвращает current на предыдущий по mtime релиз;
  * deploy.sh вызывает publish после успешного деплоя, но сбой publish его не отменяет.
"""

import os
import subprocess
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


def _make_repo(base: Path) -> tuple[Path, Path, dict]:
    """tmp-репо с одним коммитом: bybit_ws/main_async.py (симлинк) + requirements.lock."""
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


def _write(path: Path, text: str) -> None:
    path.write_text(text, encoding='utf-8')


def _run(env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ['bash', str(SCRIPT), *args],
        capture_output=True, text=True, env=env, check=False,
    )


def _commit(repo: Path, filename: str, text: str) -> str:
    _write(repo / filename, text)
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-q', '-m', f'change {filename}')
    return _git(repo, 'rev-parse', '--short', 'HEAD')


@pytest.fixture()
def env_setup(tmp_path):
    return _make_repo(tmp_path)


def test_publish_creates_release_and_points_current(env_setup):
    """publish HEAD → каталог релиза с полным кодом и current на него."""
    repo, releases, env = env_setup
    sha = _git(repo, 'rev-parse', '--short', 'HEAD')

    res = _run(env, 'publish')
    assert res.returncode == 0, res.stderr + res.stdout
    assert f'✅ published {sha}' in res.stdout

    target = releases / sha
    assert target.is_dir()
    assert (target / 'bybit_ws' / 'main_async.py').exists()
    assert (target / 'requirements.lock').exists()
    assert (target / 'hello.py').read_text(encoding='utf-8') == 'VALUE = 1\n'

    current = releases / 'current'
    assert current.is_symlink()
    assert os.readlink(current) == str(target)


def test_publish_second_commit_switches_current_and_keeps_old(env_setup):
    """Второй publish переводит current на новый релиз, первый каталог остаётся."""
    repo, releases, env = env_setup
    first = _git(repo, 'rev-parse', '--short', 'HEAD')
    assert _run(env, 'publish').returncode == 0

    second = _commit(repo, 'hello.py', 'VALUE = 2\n')
    res = _run(env, 'publish')
    assert res.returncode == 0, res.stderr + res.stdout

    assert (releases / 'current').is_symlink()
    assert os.readlink(releases / 'current') == str(releases / second)
    assert (releases / first).is_dir(), 'старый релиз удалён — откат невозможен'
    assert (releases / second / 'hello.py').read_text(encoding='utf-8') == 'VALUE = 2\n'


def test_rollback_returns_current_to_previous_release(env_setup):
    """rollback без аргумента (dry) возвращает current на предыдущий по mtime релиз."""
    repo, releases, env = env_setup
    first = _git(repo, 'rev-parse', '--short', 'HEAD')
    assert _run(env, 'publish').returncode == 0
    second = _commit(repo, 'hello.py', 'VALUE = 2\n')
    assert _run(env, 'publish').returncode == 0
    assert os.readlink(releases / 'current') == str(releases / second)

    res = _run(env, 'rollback')
    assert res.returncode == 0, res.stderr + res.stdout
    assert os.readlink(releases / 'current') == str(releases / first)
    assert 'dry' in res.stdout, 'в тесте рестарт должен быть пропущен (BYBIT_NO_RESTART=1)'


def test_publish_rejects_dirty_tree(env_setup):
    """Грязное (untracked) дерево → publish exit 2, current не создан."""
    repo, releases, env = env_setup
    _write(repo / 'untracked.py', 'X = 1\n')

    res = _run(env, 'publish')
    assert res.returncode == 2, f'ожидался exit 2, получено {res.returncode}: {res.stdout}'
    assert not (releases / 'current').exists()
    assert 'грязное' in res.stderr


def test_publish_preserves_symlinks(env_setup):
    """Симлинки репо (bybit_ws/* -> ../*.py) остаются симлинками в релизе."""
    repo, releases, env = env_setup
    (repo / 'bybit_ws' / 'helper.py').symlink_to('../hello.py')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-q', '-m', 'symlink helper')
    sha = _git(repo, 'rev-parse', '--short', 'HEAD')
    assert _run(env, 'publish').returncode == 0

    link = releases / sha / 'bybit_ws' / 'main_async.py'
    assert link.is_symlink(), 'git archive/tar потерял симлинк'
    assert os.readlink(link) == '../main_async.py'
    helper = releases / sha / 'bybit_ws' / 'helper.py'
    assert helper.is_symlink() and os.readlink(helper) == '../hello.py'
    assert helper.read_text(encoding='utf-8') == 'VALUE = 1\n', 'симлинк ведёт не на файл релиза'


def test_deploy_calls_publish_after_success_without_failing_deploy():
    """deploy.sh вызывает releases.sh publish после успешного деплоя, сбой publish не фатален."""
    text = DEPLOY.read_text(encoding='utf-8')
    assert 'releases.sh" publish' in text, 'в deploy.sh нет вызова scripts/releases.sh publish'
    publish_idx = text.index('releases.sh" publish')
    assert publish_idx > text.index('✅ Деплой успешен'), 'publish стоит до успешного завершения деплоя'
    tail = text[publish_idx:]
    assert '|| echo' in tail, 'сбой publish отменит уже состоявшийся деплой'
    assert '--from' in tail and 'rev-parse HEAD' in tail
