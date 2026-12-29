#!/usr/bin/env bash
# releases.sh — релизы bybit-ws: код коммита в ~/bybit-ws-releases/<sha> + атомарный
# симлинк current + откат на предыдущий релиз.
#
# Использование:
#   scripts/releases.sh publish [--from <sha>]   # git archive HEAD → releases/<short_sha> → current
#   scripts/releases.sh list                     # релизы по возрастанию mtime + куда смотрит current
#   scripts/releases.sh rollback [<sha>]         # переключить current + рестарт + canary
#   scripts/releases.sh doctor                   # current, число релизов, возраст health.txt
#
# Переменные окружения (для тестов; по умолчанию — боевые пути):
#   BYBIT_REPO=~/bybit-ws            BYBIT_RELEASES_DIR=~/bybit-ws-releases
#   BYBIT_HEALTH_FILE=.../health.txt BYBIT_NO_RESTART=1 (dry: без systemctl)
#
# Состояние (БД, логи, конфиг) в релиз НЕ входит: релиз — только код.
set -euo pipefail

REPO="${BYBIT_REPO:-$HOME/bybit-ws}"
RELEASES_DIR="${BYBIT_RELEASES_DIR:-$HOME/bybit-ws-releases}"
CURRENT="$RELEASES_DIR/current"
HEALTH_FILE="${BYBIT_HEALTH_FILE:-$HOME/.local/share/bybit-ws/health.txt}"
NO_RESTART="${BYBIT_NO_RESTART:-0}"
RETENTION="${BYBIT_RELEASE_RETENTION:-5}"
UNIT="bybit-ws"
MAX_CHECKS=8
MAX_HEALTH_AGE=60

_die() { echo "❌ $*" >&2; exit 1; }
_git() { git -C "$REPO" "$@"; }

# ── релизы на диске ─────────────────────────────────────────────────────────
# Каталоги релизов по возрастанию mtime (свежие в конце), tie-break по имени —
# два publish в одну секунду дают одинаковый mtime, порядок не должен плавать.
_release_dirs() {
    [ -d "$RELEASES_DIR" ] || return 0
    find "$RELEASES_DIR" -mindepth 1 -maxdepth 1 -type d ! -name '.*' -printf '%T@ %p\n' 2>/dev/null \
        | sort -k1,1n -k2,2 \
        | cut -d' ' -f2-
}

# Имя каталога, на который смотрит current (пусто, если симлинка нет).
_current_name() {
    local target
    target=$(readlink "$CURRENT" 2>/dev/null || true)
    [ -n "$target" ] && basename "$target"
}

# ── retention ──────────────────────────────────────────────────────────────
# Оставить RETENTION самых свежих релизов (по mtime) + тот, на который смотрит
# current: его нельзя удалять, пока процесс работает из этого каталога.
_prune_releases() {
    local cur paths total i name path
    cur=$(_current_name)
    paths=$(_release_dirs | tac)   # свежие в начале
    total=$(printf '%s\n' "$paths" | grep -c . || true)
    [ "$total" -gt "$RETENTION" ] || return 0

    i=0
    while IFS= read -r path; do
        [ -n "$path" ] || continue
        i=$((i + 1))
        name=$(basename "$path")
        [ "$i" -le "$RETENTION" ] && continue
        [ "$name" = "$cur" ] && continue
        rm -rf "$path"
        echo "🧹 удалён старый релиз: $name"
    done <<< "$paths"
}

# ── publish ────────────────────────────────────────────────────────────────
_require_clean_tree() {
    local dirty
    dirty=$(_git status --porcelain --untracked-files=normal | grep -v '^!!' || true)
    if [ -n "$dirty" ]; then
        echo "⚠️  рабочее дерево грязное — publish отменён" >&2
        printf '%s\n' "$dirty" | head -20 >&2
        exit 2
    fi
}

cmd_publish() {
    local from="HEAD" sha short target tmp
    while [ $# -gt 0 ]; do
        case "$1" in
            --from) from="${2:?--from требует sha}"; shift 2 ;;
            --from=*) from="${1#--from=}"; shift ;;
            *) _die "publish: неизвестный аргумент: $1" ;;
        esac
    done

    _git rev-parse --git-dir >/dev/null 2>&1 || _die "не git-репозиторий: $REPO"
    _require_clean_tree

    sha=$(_git rev-parse --verify "${from}^{commit}" 2>/dev/null) || _die "нет коммита: $from"
    short=$(_git rev-parse --short "$sha")
    target="$RELEASES_DIR/$short"
    tmp="$RELEASES_DIR/.tmp-$short-$$"

    # Релиз уже опубликован и на него смотрит current: переписывать каталог
    # нельзя — из него работает живой процесс (cwd). Выходим до любых rm.
    if [ -d "$target" ] && [ -L "$CURRENT" ] && [ "$(_current_name)" = "$short" ]; then
        echo "ℹ️  $short уже опубликован (current)"
        echo "   sha=$sha"
        echo "   target=$target"
        exit 0
    fi

    mkdir -p "$RELEASES_DIR"
    rm -rf "$tmp"
    mkdir -p "$tmp"
    # git archive сохраняет симлинки (bybit_ws/* -> ../*.py) — tar их разворачивает.
    if ! _git archive --format=tar "$sha" | tar -x -C "$tmp"; then
        rm -rf "$tmp"
        _die "git archive $short провален"
    fi

    if [ ! -e "$tmp/bybit_ws/main_async.py" ] || [ ! -e "$tmp/requirements.lock" ]; then
        rm -rf "$tmp"
        _die "в релизе нет bybit_ws/main_async.py или requirements.lock"
    fi

    # Подмена каталога релиза целиком, затем атомарный rename симлинка current.
    rm -rf "$target"
    mv "$tmp" "$target"
    ln -sfn "$target" "$CURRENT"

    echo "✅ published $short -> $target"
    echo "   sha=$sha"
    echo "   current -> $target"

    _prune_releases
}

# ── list ───────────────────────────────────────────────────────────────────
cmd_list() {
    local cur path paths
    cur=$(_current_name)
    echo "releases: $RELEASES_DIR"
    paths=$(_release_dirs)
    if [ -z "$paths" ]; then
        echo "  (пусто)"
    else
        while IFS= read -r path; do
            [ -n "$path" ] || continue
            if [ "$(basename "$path")" = "$cur" ]; then
                echo "  * $(basename "$path")  (mtime $(stat -c %y "$path"))  <- current"
            else
                echo "    $(basename "$path")  (mtime $(stat -c %y "$path"))"
            fi
        done <<< "$paths"
    fi
    if [ -n "$cur" ]; then
        echo "current -> $RELEASES_DIR/$cur"
    else
        echo "current -> (не задан)"
    fi
}

# ── rollback ───────────────────────────────────────────────────────────────
# Релиз по аргументу: точное имя каталога либо однозначный префикс sha.
_resolve_release() {
    local want="$1" path match=""
    if [ -d "$RELEASES_DIR/$want" ]; then
        printf '%s\n' "$RELEASES_DIR/$want"
        return 0
    fi
    while IFS= read -r path; do
        [ -n "$path" ] || continue
        case "$(basename "$path")" in
            "$want"*) match="$path" ;;
        esac
    done <<< "$(_release_dirs)"
    [ -n "$match" ] || _die "нет релиза: $want (см. releases.sh list)"
    printf '%s\n' "$match"
}

# Предыдущий релиз: самый свежий (по mtime) каталог, отличный от текущего.
_previous_release() {
    local cur path paths
    cur=$(_current_name)
    paths=$(_release_dirs | tac)
    while IFS= read -r path; do
        [ -n "$path" ] || continue
        if [ "$(basename "$path")" = "$cur" ]; then
            continue
        fi
        printf '%s\n' "$path"
        return 0
    done <<< "$paths"
}

_restart_and_canary() {
    local start_ts health_age i
    start_ts=$(date +%s)

    systemctl --user stop "$UNIT" || true
    for _ in $(seq 1 10); do
        systemctl --user is-active "$UNIT" >/dev/null 2>&1 || break
        sleep 1
    done
    if systemctl --user is-active "$UNIT" >/dev/null 2>&1; then
        echo "⚠️ SIGTERM не сработал — SIGKILL"
        systemctl --user kill -s SIGKILL "$UNIT" 2>/dev/null || true
        sleep 2
    fi
    systemctl --user start "$UNIT"
    sleep 5

    # Первая запись health.txt от НОВОГО процесса (cold start LSTM 60-90с).
    for _ in $(seq 1 60); do
        [ "$(stat -c %Y "$HEALTH_FILE" 2>/dev/null || echo 0)" -ge "$start_ts" ] && break
        sleep 3
    done

    for i in $(seq 1 "$MAX_CHECKS"); do
        sleep 5
        if ! systemctl --user is-active "$UNIT" >/dev/null 2>&1; then
            echo "❌ Check $i: service NOT active"
            return 1
        fi
        if [ ! -f "$HEALTH_FILE" ]; then
            echo "❌ Check $i: health.txt NOT FOUND"
            return 1
        fi
        health_age=$(( $(date +%s) - $(stat -c %Y "$HEALTH_FILE") ))
        if [ "$health_age" -gt "$MAX_HEALTH_AGE" ]; then
            echo "❌ Check $i: health age ${health_age}s > ${MAX_HEALTH_AGE}s"
            return 1
        fi
        echo "  ✅ Check $i: OK (health_age=${health_age}s)"
    done
    return 0
}

cmd_rollback() {
    local want="${1:-}" target prev
    [ -d "$RELEASES_DIR" ] || _die "нет каталога релизов: $RELEASES_DIR"

    if [ -n "$want" ]; then
        target=$(_resolve_release "$want")
    else
        target=$(_previous_release)
    fi
    [ -n "$target" ] || _die "нет предыдущего релиза для отката"

    prev=$(readlink "$CURRENT" 2>/dev/null || true)
    ln -sfn "$target" "$CURRENT"
    echo "ℹ️  current -> $target"

    if [ "$NO_RESTART" = "1" ]; then
        echo "🧪 rollback dry: рестарт и canary пропущены (BYBIT_NO_RESTART=1)"
        return 0
    fi

    if _restart_and_canary; then
        echo "✅ rollback -> $(basename "$target")"
        return 0
    fi

    echo "⚠️ canary провален — возвращаю current на $( [ -n "$prev" ] && basename "$prev" || echo '(не задан)' )"
    if [ -n "$prev" ]; then
        ln -sfn "$prev" "$CURRENT"
    else
        rm -f "$CURRENT"
    fi
    systemctl --user restart "$UNIT" || true
    return 1
}

# ── doctor ─────────────────────────────────────────────────────────────────
# cwd живого процесса сервиса: readlink /proc/<ExecMainPID>/cwd.
_pid_cwd() {
    local pid
    pid=$(systemctl --user show "$UNIT" -p ExecMainPID --value 2>/dev/null || true)
    [ -n "$pid" ] && [ "$pid" != "0" ] || { echo "(неизвестно)"; return 0; }
    readlink "/proc/$pid/cwd" 2>/dev/null || echo "(неизвестно)"
}

cmd_doctor() {
    local cur paths count=0 age pid_cwd matches
    cur=$(readlink "$CURRENT" 2>/dev/null || true)
    paths=$(_release_dirs)
    while IFS= read -r _; do
        [ -n "$_" ] && count=$((count + 1))
    done <<< "$paths"

    pid_cwd=$(_pid_cwd)
    matches=no
    if [ -n "$cur" ] && [ "$pid_cwd" = "$cur" ]; then
        matches=yes
    fi

    echo "releases_dir: $RELEASES_DIR"
    echo "current:      ${cur:-(не задан)}"
    if [ -n "$cur" ] && [ ! -d "$cur" ]; then
        echo "⚠️  current указывает в несуществующий каталог"
    fi
    echo "релизов:      $count"
    echo "pid_cwd:      $pid_cwd"
    echo "current_matches_process: $matches"
    if [ -f "$HEALTH_FILE" ]; then
        age=$(( $(date +%s) - $(stat -c %Y "$HEALTH_FILE") ))
        echo "health_age:   ${age}s"
    else
        echo "health_age:   health.txt не найден ($HEALTH_FILE)"
    fi
    echo "restart:      $([ "$NO_RESTART" = "1" ] && echo 'dry (BYBIT_NO_RESTART=1)' || echo "systemctl --user restart $UNIT")"
}

usage() {
    echo "Использование: $(basename "$0") {publish [--from <sha>]|list|rollback [<sha>]|doctor}" >&2
}

main() {
    local cmd="${1:-}"
    [ $# -gt 0 ] && shift
    case "$cmd" in
        publish)  cmd_publish "$@" ;;
        list)     cmd_list ;;
        rollback) cmd_rollback "$@" ;;
        doctor)   cmd_doctor ;;
        *)        usage; exit 2 ;;
    esac
}

main "$@"
