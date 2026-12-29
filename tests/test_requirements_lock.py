"""requirements.lock ↔ requirements.txt ↔ установленное окружение; guard в deploy.sh.

Контракт:
  * `requirements.lock` лежит в корне и пинит `name==version` (шапка — генератор/дата/Python);
  * каждая верхняя зависимость `requirements.txt` закреплена и версия совпадает с
    установленной в текущем интерпретаторе;
  * в lock нет пакетов «со стороны» — только верхние + их транзитивное закрытие;
  * `deploy.sh` валит деплой на грязном дереве (включая untracked) без `--force`.
"""

import importlib.metadata
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
REQ_FILE = ROOT / 'requirements.txt'
LOCK_FILE = ROOT / 'requirements.lock'
DEPLOY = ROOT / 'deploy.sh'

_REQ_LINE = re.compile(r'^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(?:>=|==|<=|<|~=|!=)\s*[0-9]')
_PIN_LINE = re.compile(r'^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)$')
_EXTRA_MARKER = re.compile(r'\bextra\s*==')
_NAME_RE = re.compile(r'^\s*([A-Za-z0-9][A-Za-z0-9._-]*)')
MAX_DEPTH = 3


def _norm(name: str) -> str:
    return re.sub(r'[-_.]+', '-', name).strip().lower()


def _top_level() -> list:
    """Нормализованные имена верхних зависимостей requirements.txt."""
    names = []
    for line in REQ_FILE.read_text(encoding='utf-8').splitlines():
        if not line.strip() or line.strip().startswith('#'):
            continue
        match = _REQ_LINE.match(line)
        assert match, f'не разобрал строку requirements.txt: {line!r}'
        norm = _norm(match.group(1))
        if norm not in names:
            names.append(norm)
    return names


def _lock_pins() -> dict:
    """{нормализованное имя: версия} из requirements.lock."""
    assert LOCK_FILE.exists(), f'нет {LOCK_FILE} — сгенерировать: /usr/bin/python3 scripts/gen_lock.py'
    pins = {}
    for lineno, line in enumerate(LOCK_FILE.read_text(encoding='utf-8').splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        match = _PIN_LINE.match(stripped)
        assert match, f'requirements.lock:{lineno}: не pin вида name==version: {line!r}'
        pins[_norm(match.group(1))] = match.group(2)
    return pins


def _closure(names: list) -> set:
    """Верхние + их транзитивное закрытие (без extra-веток), глубина ≤ MAX_DEPTH."""
    seen = set()
    queue = [(name, 0) for name in names]
    while queue:
        name, depth = queue.pop(0)
        if name in seen:
            continue
        seen.add(name)
        if depth >= MAX_DEPTH:
            continue
        try:
            requires = importlib.metadata.distribution(name).requires or []
        except importlib.metadata.PackageNotFoundError:
            continue
        for raw in requires:
            match = _NAME_RE.match(raw)
            if not match:
                continue
            if ';' in raw and _EXTRA_MARKER.search(raw.split(';', 1)[1]):
                continue
            queue.append((_norm(match.group(1)), depth + 1))
    return seen


def test_lock_exists_with_header_and_pins():
    """Lock в корне репо, шапка фиксирует источник/интерпретатор, строки — name==version."""
    assert LOCK_FILE.exists(), f'нет {LOCK_FILE}'
    text = LOCK_FILE.read_text(encoding='utf-8')
    header = '\n'.join(text.splitlines()[:4])
    assert 'generated from /usr/bin/python3 -m pip freeze' in header, f'шапка без команды генерации: {header!r}'
    assert re.search(r'Python 3\.\d+\.\d+', header), f'шапка без версии Python: {header!r}'
    assert re.search(r'\d{4}-\d{2}-\d{2}', header), f'шапка без даты: {header!r}'
    assert _lock_pins(), 'requirements.lock пуст'


CANONICAL_PY = '/usr/bin/python3'  # интерпретатор сервиса (unit ExecStart)

_REQ_FULL = re.compile(
    r'^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*'
    r'((?:(?:>=|==|<=|<|~=|!=)\s*[0-9][^,\s]*\s*,?\s*)*)'
)


def _req_specs() -> dict:
    """{нормализованное имя: [(op, version), ...]} из requirements.txt."""
    out = {}
    for line in REQ_FILE.read_text(encoding='utf-8').splitlines():
        if not line.strip() or line.strip().startswith('#'):
            continue
        m = _REQ_FULL.match(line)
        assert m, f'не разобрал строку requirements.txt: {line!r}'
        ops = []
        for part in m.group(2).split(','):
            part = part.strip()
            if not part:
                continue
            for op in ('>=', '<=', '==', '!=', '~=', '<', '>'):
                if part.startswith(op):
                    ops.append((op, part[len(op):].strip()))
                    break
        out[_norm(m.group(1))] = ops
    return out


def _version_ok(version: str, ops: list) -> list:
    """Нарушенные операторы для версии (packaging; пустой список = все ОК)."""
    from packaging.specifiers import SpecifierSet

    spec = SpecifierSet(','.join(f'{op}{ver}' for op, ver in ops))
    return [] if spec.contains(version, prereleases=True) else [
        f'{op}{ver}' for op, ver in ops if not SpecifierSet(f'{op}{ver}').contains(version, prereleases=True)
    ]


def test_every_top_requirement_pinned():
    """Все 11 верхних зависимостей закреплены `==`, пины удовлетворяют requirements.txt."""
    pins = _lock_pins()
    specs = _req_specs()
    assert len(specs) == 11, f'ожидалось 11 верхних зависимостей, разобрано {len(specs)}: {sorted(specs)}'
    problems = []
    for name, ops in specs.items():
        if name not in pins:
            problems.append(f'{name}: нет в requirements.lock')
            continue
        bad = _version_ok(pins[name], ops) if ops else []
        if bad:
            problems.append(f'{name}: пин {pins[name]} не удовлетворяет {bad}')
    assert not problems, 'lock не соответствует требованиям:\n  ' + '\n  '.join(problems)


@pytest.mark.skipif(
    sys.executable != CANONICAL_PY,
    reason='сверка lock с установленным — только в каноническом окружении сервиса '
           '(/usr/bin/python3 3.12); в CI ставится requirements.txt (>=) на python 3.11',
)
def test_every_top_requirement_matches_installed():
    """В окружении сервиса версии из lock совпадают с установленными."""
    pins = _lock_pins()
    problems = []
    for name in _top_level():
        try:
            installed = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            problems.append(
                f'{name}: не установлен в {sys.executable} — окружение ≠ требования '
                '(нужен интерпретатор сервиса /usr/bin/python3)'
            )
            continue
        if pins[name] != installed:
            problems.append(f'{name}: lock={pins[name]} != установлено {installed}')
    assert not problems, 'расхождения lock/окружение:\n  ' + '\n  '.join(problems)


@pytest.mark.skipif(
    sys.executable != CANONICAL_PY,
    reason='транзитивное закрытие по метаданным окружения — только в каноническом '
           'окружении (/usr/bin/python3 3.12)',
)
def test_lock_has_no_foreign_packages():
    """В lock только верхние зависимости и их транзитивное закрытие — не весь pip freeze."""
    pins = set(_lock_pins())
    allowed = _closure(_top_level())
    foreign = sorted(pins - allowed)
    assert not foreign, f'в lock чужие пакеты (не из requirements.txt и не их зависимости): {foreign}'


def test_deploy_guard_rejects_dirty_tree_and_untracked():
    """deploy.sh проверяет `git status --porcelain` и выходит с 1 без --force."""
    text = DEPLOY.read_text(encoding='utf-8')
    assert 'git status --porcelain' in text, 'в deploy.sh нет git status --porcelain (untracked не видны)'
    assert 'git status --short' in text, 'в deploy.sh нет вывода списка грязных файлов'
    assert '--force' in text, 'в deploy.sh нет флага --force для совместимости'
    guard_idx = text.index('git status --porcelain')
    assert 'exit 1' in text[guard_idx:], 'после guard на грязное дерево нет exit 1'
    # guard должен стоять до рестарта сервиса: иначе грязный код уже задеплоен
    assert guard_idx < text.index('systemctl --user stop'), 'guard стоит после рестарта сервиса'
    assert os.access(DEPLOY, os.R_OK)
