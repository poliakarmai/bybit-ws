#!/usr/bin/env bash
# deploy.sh — деплой bybit-ws: тесты → рестарт → canary
# Сервис работает из WorkingDirectory (~/bybit-ws-releases/current) — симлинка на релиз-
# снапшот коммита (scripts/releases.sh publish, git archive); ~/bybit-ws — только репо.
# Использование: bash deploy.sh [--force]
set -euo pipefail

REPO=~/bybit-ws
VERSION=$(date +%Y%m%d_%H%M%S)

echo "🚀 Deploy bybit-ws @ $VERSION"

# ── 1. Проверить что репо чистый ──
cd "$REPO"
if ! git diff --quiet 2>/dev/null; then
    echo "⚠️  Незакоммиченные изменения. --force для принудительного деплоя."
    [ "${1:-}" = "--force" ] || exit 1
fi

# untracked/modified-код в проде: deploy идёт из WorkingDirectory, поэтому
# untracked-файлы тоже попадают в сервис. `git diff --quiet` их не видит.
if [ -n "$(git status --porcelain --untracked-files=normal | grep -v '^!!')" ]; then
    echo "⚠️  Untracked/modified файлы в рабочем дереве — deploy из WorkingDirectory:"
    git status --short | head -20
    [ "${1:-}" = "--force" ] || { echo "❌ commit/stash или --force"; exit 1; }
fi

# ── 2. Логическая целостность ──
echo "🧠 Logic integrity tests..."
python3 test_logic_integrity.py || {
    echo "❌ Logic integrity failed — деплой отменён"
    exit 1
}

# ── 3. Smoke-тесты ──
echo "🧪 Smoke-тесты..."
python3 test_smoke.py || {
    echo "❌ Smoke-тесты провалились — деплой отменён"
    exit 1
}

# ── 4. Релиз-снапшот кода (scripts/releases.sh) ДО рестарта ──
# publish обязан идти раньше рестарта: если unit смотрит в ~/bybit-ws-releases/current,
# то рестарт поднимет старый релиз, а publish переключит current уже после.
# Сбой publish деплой не отменяет — только предупреждение.
echo "📦 publish релиза..."
bash "$REPO/scripts/releases.sh" publish --from "$(git rev-parse HEAD)" \
    || echo "⚠️ publish releases: failed (deploy продолжается)"

# ── 5. Graceful рестарт ──
echo "🔄 Рестарт сервиса..."
START_TS=$(date +%s)
systemctl --user stop bybit-ws
for i in $(seq 1 10); do
    systemctl --user is-active bybit-ws > /dev/null 2>&1 || break
    sleep 1
done
systemctl --user is-active bybit-ws > /dev/null 2>&1 && {
    echo "⚠️ SIGTERM не сработал — SIGKILL"
    systemctl --user kill -s SIGKILL bybit-ws 2>/dev/null || true
    sleep 2
}
systemctl --user start bybit-ws
sleep 5

# Ждём первую запись health.txt от НОВОГО процесса: после рестарта файл держит
# mtime прошлого запуска, а cold start (LSTM/torch) пишет первый health через
# 60-90с — canary падал на 62с, хотя сервис жив (10.11.2026).
HEALTH_FILE=~/.local/share/bybit-ws/health.txt
for _ in $(seq 1 60); do
    [ "$(stat -c %Y "$HEALTH_FILE" 2>/dev/null || echo 0)" -ge "$START_TS" ] && break
    sleep 3
done

# ── 6. Canary monitoring ──
MAX_CHECKS=8
MAX_HEALTH_AGE=60

echo "🐤 Canary: $MAX_CHECKS checks..."
for i in $(seq 1 $MAX_CHECKS); do
    sleep 5
    if ! systemctl --user is-active bybit-ws > /dev/null 2>&1; then
        echo "❌ Check $i: service NOT active"
        exit 1
    fi

    if [ ! -f "$HEALTH_FILE" ]; then
        echo "❌ Check $i: health.txt NOT FOUND"
        exit 1
    fi

    health_age=$(($(date +%s) - $(stat -c %Y "$HEALTH_FILE")))
    if [ "$health_age" -gt "$MAX_HEALTH_AGE" ]; then
        echo "❌ Check $i: health age ${health_age}s > ${MAX_HEALTH_AGE}s"
        exit 1
    fi

    echo "  ✅ Check $i: OK (health_age=${health_age}s)"
done

# ── Check 9: процесс реально работает из current ──
# is-active и readlink current недостаточны: нужен cwd живого процесса
# (ExecMainPID), иначе рестарт мог поднять старый каталог. Пока unit не
# переключён на ~/bybit-ws-releases (WorkingDirectory = %h/bybit-ws) — soft-warn.
cur=$(readlink "$HOME/bybit-ws-releases/current" 2>/dev/null || true)
pid=$(systemctl --user show bybit-ws -p ExecMainPID --value 2>/dev/null || true)
cwd=$(readlink "/proc/$pid/cwd" 2>/dev/null || true)
WD=$(systemctl --user show bybit-ws -p WorkingDirectory --value 2>/dev/null || true)
if [ -z "$cur" ] || [ -z "$cwd" ]; then
    echo "⚠️ Check 9: cwd процесса (${cwd:-неизвестно}) или current (${cur:-не задан}) недоступны — пропуск"
elif [ "$cwd" != "$cur" ]; then
    case "$WD" in
        *bybit-ws-releases*)
            echo "❌ Check 9: cwd процесса ($cwd) != current ($cur)"
            exit 1
            ;;
        *)
            echo "⚠️ Check 9: cwd ($cwd) != current ($cur) — unit ещё на ~/bybit-ws (норм до переключения)"
            ;;
    esac
else
    echo "  ✅ Check 9: cwd процесса == current ($cur)"
fi

echo "✅ Деплой успешен"
git rev-parse HEAD > ~/.local/share/bybit-ws/.last_deploy_sha
echo "Записан SHA: $(git rev-parse --short HEAD)"
echo "   Версия: $(git -C "$REPO" rev-parse --short HEAD)"
exit 0