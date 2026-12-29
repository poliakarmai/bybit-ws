# Карта документации bybit-ws

**Русский** · [English](INDEX.en.md)

> Обновлено 2026-12-29. Версия продукта — **11.5.0** (`pyproject.toml`, `CHANGELOG.md`).
> Правило: **если файл противоречит коду — прав код.** Живые числа: `state.db`, RPC `/metrics`/`/positions`, `verify.sh`.

## Читать (актуальное)

| Файл | О чём | Статус |
|------|-------|--------|
| [../AGENTS.md](../AGENTS.md) | Навигация для AI-агентов: структура, снимок метрик, RPC, тесты, ловушки | ✅ сверено 29.12 |
| [../README.md](../README.md) | Продуктовое описание для людей | ✅ 29.12 |
| [ARCHITECTURE.md](ARCHITECTURE.md) · [EN](ARCHITECTURE.en.md) | Как устроено: цикл, модули, data flow, флаги, деплой релизами | ✅ 29.12, сверено с кодом |
| [API.md](API.md) · [EN](API.en.md) | Реальные REST-маршруты из `rpc.py`, auth, WS-порт | ✅ переписан 25.10, сверен 01.11 (31 GET пробиты живьём) |
| [CAPABILITIES.md](CAPABILITIES.md) · [EN](CAPABILITIES.en.md) | Функциональность: вход, SL/TP, JUNK, BlackSwan, флаги | ✅ 29.12 (флаги) |
| [ROADMAP.md](ROADMAP.md) · [EN](ROADMAP.en.md) | План и статус фаз | ✅ 29.12 (тесты 1013, quality gates) |
| [SECURITY.md](SECURITY.md) · [EN](SECURITY.en.md) | Секреты, модель угроз, аудит | ⚠️ 14.10, пути сверены 29.12 |
| [TROUBLESHOOTING.md](TROUBLESHOOTING.md) | 60+ причин поломок | ⚠️ 02.08, §9 (синхронизация) переписан под релизы 29.12 |
| [SELF_LEARN.md](SELF_LEARN.md) · [EN](SELF_LEARN.en.md) | Самообучение v10 | ⚠️ 04.08, механики те же, числа/триггеры сверять с AGENTS.md |
| [strategy-tuning-lane.md](strategy-tuning-lane.md) | Порядок изменения порогов стратегии (before/after 168h, откат) | ✅ 29.12 (порог входа 1 %) |
| [../deploy/README-releases.md](../deploy/README-releases.md) | Релизы: `scripts/releases.sh` publish/list/rollback/doctor, retention, Check 9 | ✅ 29.12 |
| [history.md](history.md) | История фаз 1–8 | 📜 историческое |
| [PRD-one-click.md](PRD-one-click.md) | One-click торговля | 📜 ТЗ, не отчёт о реализации |
| [experiment-tree-design.md](experiment-tree-design.md), [experiment-tree-TZ.md](experiment-tree-TZ.md) | Experiment Tree: дизайн и ТЗ | ✅ соответствует `bybit_ws/experiments/` |
| [experiment-sweep-results.md](experiment-sweep-results.md) | Свип параметров 16.09: 10 тикеров × 15 вариантов — вывод «эдж в выборе символа» | 📜 отчёт, числа со датой 16.09 |
| [WEBHOOKS.md](WEBHOOKS.md) | Payload-структура alert-событий (ENTRY/SL/TP/…) для внешних потребителей | ✅ 26.10 |
| [research/](research/) | A/B-эксперименты с датой и вердиктом | 📜 отчёты, не инструкции |
| [REPORT-10x.md](REPORT-10x.md) | Отчёт по x10-стратегиям (выборки нет, 8 сделок) | 📜 31.10 |
| [../REVIEW.md](../REVIEW.md) | Правила ревью (что считается поломкой) | ✅ 20.10 |
| [../CHANGELOG.md](../CHANGELOG.md) | История версий | ✅ 25.10 |
| [../ONBOARDING.md](../ONBOARDING.md) · [EN](../ONBOARDING.en.md) | Пошагово с нуля | ⚠️ 04.08 |

## Архив (не инструкция)

`docs/archive/` — файлы, описывающие удалённое поведение. Помечены баннером; читать только как историю:
`README-v4.md` (онбординг v4.x), `bybit-ws-full-2026-08.md` (v7.x), `openwiki/*` (English, v7.7),
`DESIGN-STRATEGIES-v3.12.md`. В корне исторические: [../DESIGN.md](../DESIGN.md) (v3.11.1),
[../DESIGN-STRATEGIES.md](../DESIGN-STRATEGIES.md).

## Инварианты документации

1. Цифры (сделки, PnL, WR, PF, комиссии) — только со снимком и датой; «на 25.10» без даты = не число.
2. Трендовые числа берутся из `trade_history` с `strategy='auto' AND manual=0`; `side` там — сторона **закрытия** (`Buy`=закрыл SHORT).
3. Деньги аккаунта — `transaction-log.change` (net) / `cashFlow` (gross), не `Σ trade_history.pnl`.
4. Эндпоинты — только те, что есть в `do_GET`/`do_POST` в `rpc.py`.
5. Флаги — «прод» = значение из `~/.config/bybit-ws/env`, «дефолт» = значение в коде; не смешивать.
6. Тесты: `python3 test_smoke.py` → 52/52; `python3 -m pytest -q` → всё зелёное (число не фиксируем, смотри вывод прогона).
