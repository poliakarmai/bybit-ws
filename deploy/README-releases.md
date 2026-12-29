# Релизы bybit-ws (`scripts/releases.sh`)

Сервис запускается из `~/bybit-ws-releases/current` — симлинка на каталог релиза
`~/bybit-ws-releases/<short_sha>/` (снимок кода коммита через `git archive`).
`~/bybit-ws` остаётся как есть: там `.git`, worktree и всё, что пишут cron/скрипты.

- Публикация (по умолчанию HEAD, дерево обязано быть чистым, иначе exit 2):
  `bash scripts/releases.sh publish [--from <sha>]` — `git archive` → каталог релиза →
  проверка `bybit_ws/main_async.py` и `requirements.lock` → атомарный `ln -sfn` на `current`.
  `deploy.sh` вызывает publish сам после `✅ Деплой успешен`; сбой publish деплой не отменяет.
- Список: `bash scripts/releases.sh list` (по возрастанию mtime, `*` — текущий).
- Откат: `bash scripts/releases.sh rollback [<sha>]` — без аргумента берёт предыдущий по mtime
  релиз, переключает `current`, делает `systemctl --user restart bybit-ws` и canary
  (health.txt mtime ≥ START_TS, 8 проверок × 5с, MAX_HEALTH_AGE=60); при провале возвращает
  `current` назад и выходит с 1. `BYBIT_NO_RESTART=1` — сухой прогон без systemctl.
- Диагностика: `bash scripts/releases.sh doctor` — current, число релизов, возраст health.txt,
  `pid_cwd` (cwd живого процесса) и `current_matches_process` (процесс реально на current).
- Retention: держатся `BYBIT_RELEASE_RETENTION` (дефолт 5) самых свежих релизов; `current` не удаляется.
  Publish на уже текущий `<sha>` — no-op (каталог не пересобирается, `current` не дёргается).
- Переменные для тестов/сухого прогона: `BYBIT_REPO`, `BYBIT_RELEASES_DIR`, `BYBIT_HEALTH_FILE`, `BYBIT_NO_RESTART=1`.
- Состояние в релиз НЕ входит: `~/.local/share/bybit-ws` (БД, логи, health) и
  `~/.config/bybit-ws` (config.yaml, env) живут отдельно и симлинками не переключаются.
- Установка юнита на релизный путь: `deploy/bybit-ws.service.release` →
  `~/.config/systemd/user/bybit-ws.service` + `systemctl --user daemon-reload`
  (делает оркестратор; в скрипте рестарт не выполняется).

Тесты: `tests/test_releases_script.py` (все прогоны в tmp: `BYBIT_REPO`, `BYBIT_RELEASES_DIR`).
