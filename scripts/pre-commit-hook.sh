#!/usr/bin/env bash
# pre-commit (bybit-ws): быстрый тир dev-quality-gates — только staged-файлы.
# Правило: в коммит не попадает код, который не прошёл ruff и typos.
# Полный набор (mypy, shellcheck, deptry, pytest) — checks.sh на pre-push/CI.
#
# Обход: git commit --no-verify. Коммит-хук — удобство, а не гейт: гейт — CI.

cd "$(git rev-parse --show-toplevel)" || exit 1

files=$(git diff --cached --name-only --diff-filter=ACM)
[ -z "$files" ] && exit 0

py=$(printf '%s\n' "$files" | grep -E '\.py$' || true)
if [ -n "$py" ]; then
  if ! command -v ruff >/dev/null 2>&1; then
    echo "pre-commit: ruff не установлен (pip install -r requirements-dev.txt)" >&2
    exit 1
  fi
  if ! printf '%s\n' "$py" | xargs ruff check --output-format=concise; then
    echo "pre-commit: ruff нашёл замечания выше — исправь или git commit --no-verify" >&2
    exit 1
  fi
fi

if command -v typos >/dev/null 2>&1; then
  if ! printf '%s\n' "$files" | xargs -r typos --format brief; then
    echo "pre-commit: typos нашёл опечатки — исправь (словарь: _typos.toml)" >&2
    exit 1
  fi
fi

exit 0
