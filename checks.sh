#!/usr/bin/env bash
# checks.sh — одна команда, которая гоняет ВСЕ проверки качества (dev-quality-gates).
#
# Запуск:   bash checks.sh            (exit 0 = всё зелёное)
# CI гоняет ТУ ЖЕ команду (шаг "Quality gates" в .github/workflows/test.yml) —
# чтобы хук и CI не разъезжались.
#
# Тир-схема: pre-commit (быстро, только staged) — ruff + typos;
#            pre-push / CI (полный набор) — этот скрипт.
#
# Что проверяет:
#   1. ruff      ratchet: число находок не больше бюджета (не расти)
#   2. mypy      типы 4 core-модулей (файлы — в [tool.mypy] pyproject.toml)
#   3. shellcheck *.sh (только warning+; info не гейтят)
#   4. typos     опечатки (словарь доменных сокращений — _typos.toml)
#   5. deptry    объявленные зависимости против импортов (baseline — pyproject)
#   6. pytest    полный сьют, без integration
#
# Инструменты ставятся в requirements-dev.txt (ruff, typos, shellcheck-py, deptry).

set -uo pipefail
cd "$(dirname "$0")" || exit 1

FAIL=0
note_fail() { FAIL=$((FAIL + 1)); }
hdr() { printf '\n\033[1m── %s\033[0m\n' "$1"; }

# Интерпретатор: на хосте сервисный /usr/bin/python3 (в нём pytest/mypy), в CI —
# python3 из setup-python. Берём первый, у которого есть нужные модули;
# переопределяется через CHECKS_PYTHON.
if [ -n "${CHECKS_PYTHON:-}" ]; then
  PY="$CHECKS_PYTHON"
else
  PY=""
  for cand in /usr/bin/python3 "$(command -v python3)"; do
    if [ -n "$cand" ] && [ -x "$cand" ] \
       && "$cand" -c "import pytest, mypy" >/dev/null 2>&1; then
      PY="$cand"; break
    fi
  done
  [ -n "$PY" ] || PY="$(command -v python3)"
fi
# ruff — ratchet: бюджет находок не растёт. Раньше: полный прогон 1705 ошибок
# (линт не гоняли); сейчас 46 — снижать можно, поднимать нельзя.
RUFF_BUDGET=46
hdr "ruff (ратчет ≤ $RUFF_BUDGET)"
n=$(ruff check . --output-format=concise 2>/dev/null | grep -cE '^[^ ]+:[0-9]+:[0-9]+:' || true)
echo "   находок: $n (бюджет $RUFF_BUDGET)"
if [ "$n" -gt "$RUFF_BUDGET" ]; then
  echo "   ❌ ратчет пробит — чинить, а не поднимать бюджет"
  note_fail
else
  echo "   ✅"
fi

hdr "mypy (core-модули)"
if "$PY" -m mypy --config-file pyproject.toml 2>&1 | tail -2; then
  echo "   ✅"
else
  echo "   ❌"
  note_fail
fi

hdr "shellcheck (warning+)"
if shellcheck -S warning ./*.sh scripts/*.sh 2>&1; then
  echo "   ✅"
else
  echo "   ❌"
  note_fail
fi

hdr "typos (опечатки)"
if typos . 2>&1 | tail -5; then
  echo "   ✅"
else
  echo "   ❌"
  note_fail
fi

hdr "deptry (зависимости ↔ импорты)"
if deptry . 2>&1 | tail -3; then
  echo "   ✅"
else
  echo "   ❌"
  note_fail
fi

hdr "pytest (полный сьют, без integration)"
if "$PY" -m pytest -q -m "not integration" 2>&1 | tail -3; then
  echo "   ✅"
else
  echo "   ❌"
  note_fail
fi

echo
if [ "$FAIL" -eq 0 ]; then
  echo "═══ ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ ═══"
  exit 0
fi
echo "═══ ПРОВАЛЕНО ПРОВЕРОК: $FAIL ═══"
exit 1
