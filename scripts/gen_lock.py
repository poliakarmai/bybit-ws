#!/usr/bin/env python3
"""scripts/gen_lock.py — генерация requirements.lock (stdlib only).

Берёт требования из requirements.txt, для каждого верхнего пакета фиксирует
версию, установленную в текущем интерпретаторе (`importlib.metadata`), и
добирает транзитивные зависимости до закрытия (глубина ≤ 3). `pip freeze`
целиком не используется: на хосте стоят десятки пакетов от других проектов.

Запуск (сервисный интерпретатор):
    /usr/bin/python3 scripts/gen_lock.py
"""

from __future__ import annotations

import re
import sys
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQ_FILE = ROOT / 'requirements.txt'
LOCK_FILE = ROOT / 'requirements.lock'

MAX_DEPTH = 3

# Строка требования: имя + оператор + версия (`mcp>=1.0,<2`, `mplfinance==0.12.10b0`).
_REQ_RE = re.compile(r'^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(?:>=|==|<=|<|~=|!=)\s*[0-9]')
_NAME_RE = re.compile(r'^\s*([A-Za-z0-9][A-Za-z0-9._-]*)')
_EXTRA_RE = re.compile(r'\bextra\s*==')

HEADER = (
    '# generated from /usr/bin/python3 -m pip freeze '
    '(Python {py}), {day}\n'
    '# bybit-ws — пины верхних зависимостей requirements.txt и их транзитивного\n'
    '# закрытия (глубина ≤ 3, только установленное в этом интерпретаторе).\n'
    '# Руками не править — регенерация: /usr/bin/python3 scripts/gen_lock.py\n'
)


def normalize(name: str) -> str:
    """PEP 503: `-`/`_`/`.` → `-`, lowercase."""
    return re.sub(r'[-_.]+', '-', name).strip().lower()


def parse_requirements(path: Path) -> list[str]:
    """Имена верхних зависимостей из requirements.txt (нормализованные, без дублей)."""
    names: list[str] = []
    seen: set[str] = set()
    for line in path.read_text(encoding='utf-8').splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        match = _REQ_RE.match(line)
        if not match:
            raise SystemExit(f'❌ не разобрал строку requirements.txt: {line!r}')
        norm = normalize(match.group(1))
        if norm not in seen:
            seen.add(norm)
            names.append(norm)
    return names


def direct_deps(pkg: str) -> list[str]:
    """Прямые зависимости пакета (нормализованные имена).

    Ветки `extra == "..."` (speedups, test, plot, all…) отбрасываются: это
    опциональные наборы, в прод не ставятся. Зависимости с env-маркером
    оставляются — их наличие решает сам интерпретатор (нет метаданных → мимо).
    """
    try:
        requires = distribution(pkg).requires or []
    except PackageNotFoundError:
        return []
    deps: list[str] = []
    for raw in requires:
        match = _NAME_RE.match(raw)
        if not match:
            continue
        env_marker = raw.split(';', 1)[1] if ';' in raw else ''
        if _EXTRA_RE.search(env_marker):
            continue
        deps.append(normalize(match.group(1)))
    return deps


def collect(top_names: list[str]) -> tuple[dict[str, str], list[str]]:
    """Закрытие зависимостей: {имя: версия} + список нерешённых пакетов."""
    pinned: dict[str, str] = {}
    missing: list[str] = []
    queue: list[tuple[str, int]] = [(name, 0) for name in top_names]
    while queue:
        name, depth = queue.pop(0)
        if name in pinned:
            continue
        try:
            pinned[name] = version(name)
        except PackageNotFoundError:
            # Верхний пакет или безусловная зависимость без метаданных — окружение
            # не соответствует требованиям. Условные (маркер) — просто не наши.
            missing.append(name)
            continue
        if depth >= MAX_DEPTH:
            continue
        # Транзитивное закрытие до закрытия: ребёнок тоже обходится, иначе его
        # собственные зависимости (pydantic → pydantic-core) теряются.
        for dep in direct_deps(name):
            if dep not in pinned:
                queue.append((dep, depth + 1))
    return pinned, missing


def main() -> int:
    top_names = parse_requirements(REQ_FILE)
    pinned, _missing = collect(top_names)
    unresolved = [n for n in _missing if n in top_names]
    if unresolved:
        print(f'❌ не установлены (нет метаданных): {", ".join(unresolved)}', file=sys.stderr)
        return 1

    py = f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}'
    lines = [f'{name}=={ver}' for name, ver in sorted(pinned.items())]
    LOCK_FILE.write_text(
        HEADER.format(py=py, day=datetime.now(UTC).date().isoformat()) + '\n'.join(lines) + '\n',
        encoding='utf-8',
    )
    print(f'✅ закреплено пакетов: {len(lines)} → {LOCK_FILE}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
