# Roadmap — bybit-ws

Остаток после повторной оценки кода **8/10** (2026-11-12). Числа здесь — снимок
на дату; актуальные брать командами (см. `AGENTS.md` § «Живые числа»).

Процесс ревью и полные отчёты аудитов ведутся вне репозитория (публичный репо —
только код и продуктовые доки). Здесь — задачи и критерии приёмки.

## ✅ Сделано 29.12.2026 (ревью → 6 тикетов → релизы, 1013 passed)

| Что | Факт |
|---|---|
| T1 exit_reason | `3607cc4` — `exit_tag:<sym>:<side>` пишется в `apply_time_exits` до ордера; `_tagged_exit_reason`; порог `Time` в `classify_exit` = `TIME_EXIT_HOURS*0.9` (литерал 48 был недостижим: `NO_MATCH` на всех time-exit, 20 из 27) |
| T2 причина пропуска | `2ce8a19` — `_streak_skip_message` (qty/minOrderQty/margin/leverage/mult/price/step) + метка `SIZING FLOOR` (базовый размер < minOrderQty, streak ни при чём) |
| T3 страж тихих except | `ec03c52` — AST-страж расширен: + position_sizing, api, trailing_sl, auto_short, unified_sl; 6 голых `pass` → `log_event`; маркер `# silent-ok:` |
| T4 golden-тесты | `162086a` — characterization на `auto_entry_scan` (6) и `check_auto_short` (7) перед рефакторингом |
| T5 lock | `e08d8c4` — `requirements.lock` (53 пина из `/usr/bin/python3` 3.12.3, `grep -vc '^#' requirements.lock`) + `scripts/gen_lock.py` + guard на untracked в `deploy.sh`; CI-фикс `b28e640` |
| T6/T8 релизы | `91bff92`, `ec3a503` — `scripts/releases.sh` (publish/list/rollback/doctor), unit из `~/bybit-ws-releases/current`, publish ДО рестарта, no-op на текущем, retention 5, Check 9 `cwd == current`; шаблон `deploy/bybit-ws.service.release` |
| T7 extract | `6f3b40d` — `auto_entry_scan` 631 → 433 строки, 15 гейтов-хелперов под golden |
| fix self_learn | `49339bd` — `adjustments = None` до ветки journal (UnboundLocalError раз в сутки с 23.12 при пустом journal) |
| Порог входа 1 % | 28.12: `_ENTRY_MAX_SLIP_DEFAULT = 0.01` (env `BYBIT_ENTRY_MAX_SLIP`), было 3 %. Before: `fill_funnel_report.py --hours 168` → placed=163, filled=6, expired=152. Оценка через 7 дней (≈04.01.2027), откат по `docs/strategy-tuning-lane.md` |
| Quality gates | `c344411`, `1e0a743` — `checks.sh` (ruff-ратчет 46, mypy 4 файла, shellcheck, typos, deptry, pytest) в CI job `quality-gates`; GSC baseline (PR #8) |
| Тесты | **1013 collected, 5 deselected** (`pytest -q -m "not integration" --collect-only` → 1013/1018, 29.12); smoke 52/52 |

## ✅ Сделано 21–22.12.2026 (учёт входа по филлу, живой бид, cap×TTL)

| Что | Факт |
|---|---|
| Учёт входа по ФИЛЛУ | `83d9fc6` — постановка пишет `pending_entries.json` (`add_pending_entry`), строка `trade_history` и дневной счётчик появляются только в `settle_pending_entries()` при `cumExecQty>0` + `avgPrice`; отмена без исполнения = «вход не зачтён». `order_rejected()`: `retCode 0` + `Cancelled` без филла — не вход. Тесты `tests/test_entry_accounting.py` (6) |
| `EC_NoError` | `2acebf1` — у живого ордера Bybit `rejectReason='EC_NoError'`; отказ = статус Cancelled/Rejected/Deactivated без филла или rejectReason вне `{'', 'EC_NoError'}`. Первая версия заблокировала живой NEAR-ордер 22.12 04:21 |
| Цена от живого бида | `9ea5712` — `_live_bid()` (bulk `/v5/market/tickers`, `bid1Price`, TTL 15с), `post_only_safe_price()` (лимитка покупки не выше бида), потолок ENTRY CAP от `_live_bid() or bb2['cur']`. Кейс ONDO 00:01: PostOnly-режект `EC_PostOnlyWillTakeLiquidity` при рынке ниже лимитки |
| Paper-скрин cap×TTL | `scripts/paper_cap_sweep.py` — 17 сигналов эпохи 20.12, cap 1 %/1.5 %/2 %/3 % × TTL 2ч/24ч. Близкий cap даёт больше наливов, но все закрытые (n=3) — SL. **Прод-порог −3 % не меняли**, копим выборку до n≥30 (снято 28.12: порог стал 1 %, см. раздел 29.12) |
| Прочее | `acf1ec7` авто-снятие своих лимиток входа по TTL + чистка фантомных сделок; `b9d6571` универсум 30 символов (покрытие тикеров 100 %); `2e40589` убран двойной дисконт; `4e8878b` фикстура `scan` не пишет в боевые `pending_entries.json`/`ab_results` |
| Тесты | **891 passed, 5 deselected** (22.12); mypy: 0 ошибок на 4 файлах |

Первый филл новой механики: 22.12 05:10 UTC ONDOUSDT 328 шт @ $0.152 (`ae_ondousdt_1797913786`) → `trade_history`, `settle` снял pending. Открыто: 3× `partial_tp ONDO: биржа не приняла новые TP — старые оставлены`; 6 pending (NEAR 2.084, GRAM 0.6974, XRP 0.73, BTC, JTO, XLM) ждут филлов.

## ✅ Сделано 2026-12-04 (распил `rpc.py`: 2074 → 118 строк)

| Что | Факт |
|---|---|
| Модули | `rpc_transport.py` (константы, `_json_response`/`_error`, REST-обёртки, BB-кеш, `verify_state_consistency`, `_get_bb_for_symbol`, `_risk_limits`, `_hedge_idx`), `rpc_state.py` (`rpc_state`, `update_health`, `_guard_paused` — вынесены, чтобы не было циклического импорта), `rpc_auth.py` (JWT, rate limit, `do_GET`/`do_POST`), `rpc_read.py` (20 GET-эндпоинтов), `rpc_trade.py` (`scan`, `enter`, `close`, `move_sl`, `set_tp`, `kill_switch`), `rpc_admin.py` (pause/resume, logs, config, токены, ML-toggle) |
| `rpc.py` | Только docstring, импорты, WS-сервер, `RPCHandler(RpcAuthMixin, RpcReadMixin, RpcTradeMixin, RpcAdminMixin, BaseHTTPRequestHandler)`, `start_rpc_server`. Все **36** `_handle_*` на месте — сверено с исходным списком |
| Тела методов | Перенесены вербатим по AST-границам; импорты в каждом модуле собраны symtable-анализом (глобальные ссылки − собственные определения), поэтому ruff чист без «весь блок целиком» |
| Швы для monkeypatch | Хелперы в миксинах вызываются через `_rt.` (`from . import rpc_transport as _rt`). Патч копии имени ломался бы: тесты переведены на `rpc_transport.*` (`_api_call`, `_get_auth_token`, `_bybit_api`, `DATA_DIR`), тесты по исходнику — на `rpc_auth.py`/`rpc_read.py`/`rpc_trade.py` |
| Побочные находки | Убран дубль `_BB_CACHE_LOCK` (пересоздавался после `_load_bb_cache`); при вырезании по `node.lineno` терялись `@classmethod` и атрибуты класса `_OLD_TOKENS`/`_JWT_SECRET` — ловились тестами auth |
| Тесты | 35 файлов больше не полагаются на `sys.path.insert(0, '/home/openclaw')`: этот путь резолвил `bybit_ws` в КОРЕНЬ репо (там тоже `__init__.py`), а не в пакет → `ModuleNotFoundError: bybit_ws.universe` при одиночном прогоне. Теперь путь = корень репо, пакет резолвится однозначно |

## ✅ Сделано 2026-12-04 (инверсия BB-grid: пробой вместо отскока — не эдж)

| Что | Факт |
|---|---|
| Флаг `params['invert']` в `experiments/engine.py` | Те же моменты входа и тот же `min_score`, сторона зеркалится (`Buy↔Sell`); SL/TP считаются от новой стороны. Инверсия гейт не трогает — тест `tests/test_engine_invert.py` (3 теста) |
| Прогон (10 символов × 180д × 4h, paper-движок, k=2) | baseline: n=567, −$2574.19, WR 31.4%, PF 0.84, 1/10 символов в плюс. invert: n=581, **−$1150.96**, WR 34.1%, PF 0.94, 3/10 в плюс (BTC +180.67, ADA +558.81, ARB +133.32) |
| `stats_validation` | baseline Sharpe −0.0868 → −0.0987 (effective n 361); invert −0.0339 → −0.0420 (effective n 385). Требуемое n = ∞ в обоих → **edge НЕ подтверждён** |
| Вывод | Инверсия вдвое менее убыточна, но это сдвиг к нулю, а не знак: mean-reversion и breakout на BB-сетапе одинаково без эджа. Символы в плюсе нестабильны (3/10), PF<1 |

## ✅ Сделано 2026-12-04 (stats_validation: П.1–П.3, П.5 ТЗ)

| Что | Факт |
|---|---|
| `stats_validation.py` (681 LOC, stdlib-only) | Де-корреляция сделок в сетапы (П.5), поправка на множественность bonferroni/holm/BH (П.3), порог валидации `q=(z_α+z_β)²/(μ/σ)²` (П.1), advantage `|PS−PF|` только для бэктеста/синтетики (П.2). Не импортирует пакет `bybit_ws` — `__init__.py` ходит в сеть (~9 с) |
| Издержки | `trade_history.pnl` = Bybit `closedPnl`, внутри уже закрывающая комиссия; вычитается только доля открытия (`open_fee_share`, дефолт 50% `fees`) + фандинг из `funding_log`. Вычесть весь `fees` = двойной счёт |
| Окно де-корреляции | Выводится из данных: p75 времени удержания; на живой истории = **7.58 ч** (n=470) |
| Live-прогон (`--db <копия state.db> --exclude-manual`) | 625 закрытых сделок → **effective n 337** (сжатие 0.54, крупнейший сетап 74, одиночных 270). Sharpe −0.0350 → −0.0477. Требуется n = ∞ → **вердикт: edge НЕ подтверждён** |
| Тесты | `tests/test_stats_validation.py` — 54 теста; полный `pytest -m "not integration"` → **676 passed, 5 deselected** (27.6 с) |

## ✅ Сделано 2026-12-01

| Что | Факт |
|---|---|
| `bybit_ws/experiments/walkforward.py` | Конфиг выбирается на train-окне (120д), результат меряется на следующем (30д). 4 фолда × 27 конфигов, тот же кэш свечей. Вердикт: выбор параметров OOS **хуже**, чем без выбора (SOL −76.06 против −28.89; BTC −67.25, 1/4 фолдов в плюс) — трейлинг-эдж был подгонкой in-sample |
| `engine.simulate`: warmup | Окна короче 70 баров не давали ни одного входа (`closes` начинался пустым, warmup=50 съедал окно). Теперь история стартует с `klines[:warmup]`, warmup ≤ половины окна (параметр `warmup_bars`) |
| флейк `test_state_db_lock` | Тест читал `conn.execute` из двух потоков мимо лока → `sqlite3.InterfaceError` в 1 прогоне из 3. Чтение тоже под `_lock`, 5/5 прогонов зелёные |
| трейлинг SL в движке | `params['trail']` (tight 3%/gap 1%), см. `c7b062e` |

## ✅ Сделано 2026-12-03 (self-learn: counterfactual + walk-forward)

| Что | Факт |
|---|---|
| `docs/self-learn-v11-backtest-first.md` | Дизайн v11: учиться на детерминированных бэктестах с walk-forward, а не per-trade micro-fit по грязной live-истории. Недостающий кусок — один хук «промоушен → self_learn»; остальное — удаление (Phase 12) |
| Walk-forward параметров | 37 символов × 540д, 4 фолда × 27 конфигов: выбор конфига на train OOS **хуже** «среднего» (−$443 на агрегате), 21/37 символов, 33% фолдов в плюс → параметры не переносятся |
| Walk-forward отбора символа | 26 символов с полной 540д: Σ −$10 289, устойчивых 1 (BCHUSDT, и тот −$125) → отбор символа тоже без OOS-эджа на ядре |
| Counterfactual orderbook LONG | 309 отсечённых входов, forward 30д: TP 12%/SL 88%, PF 0.27, градиент монотонный по imbalance → **OB-фильтр LONG работает** (первое подтверждённое эдж-свойство live-слоя) |
| Counterfactual orderbook SHORT | 597 эпизодов: TP 44%/SL 56%, PF ~0.8, градиента нет → **SHORT imbalance-фильтр убран** (`f1950e1`) |
| Entry Judge вход | Судья получал лимитную цену входа + `bb_pos` без конвенции → ложные «BB position inconsistency». Фикс: `cur_price` в `judge_entry` + явная конвенция в промпте (`536b845`, тест `test_entry_judge_regime.py`) |
| Orderbook пороги → config | `orderbook_filter.py` читает пороги из config — калибровочный винт вместо хардкода, deep-merge (`3a71558`) |

## ✅ Сделано 2026-11-12..13 (T1, T2, T3, T4 — задеплоено)

| Что | Факт |
|---|---|
| T1: `strategy` в `trade_history` из `orderLinkId` | было `'auto'` константой у всех 203 auto-сделок за 30д; теперь `auto_entry/auto_short/reentry/dca/scalp/mean_revert/funding/pump/unknown` |
| T2: `exit_reason`: `Unknown` → `NO_LEVELS`/`NO_MATCH` | 18 сделок/−$219 за 30д были неразбираемы, теперь причина в БД + строка `❔ выход NO_*` в `events.log` |
| T4: Полный `pytest` в CI | `- run: timeout 600 python3 -m pytest -q -m "not integration"` в `.github/workflows/test.yml`; env-тесты (`test_ws_client`, `test_mtf`, `test_correlation_shadow`) изолированы; чистый `HOME` → `573 passed, 5 deselected`, exit 0 |
| T3: `place_order` для `auto_entry` и `time_exit` | `position_idx` обязателен (без дефолта `0`), поддержаны `time_in_force` и `order_link_id`; `auto_entry.py` и `time_exit.py` переведены на `api.place_order` |
| Тесты | `578 passed`, `verify.sh` exit 0 |

## → 9 (код): распил монолитов + сужение except

| Задача | Что | Файлы (LOC, 12.11) | Риск |
|---|---|---|---|
| Распилить монолиты | Разбить >1000 строк по зонам ответственности | `rpc.py` — **сделано 04.12** (2074 → 118 + 6 модулей); осталось `auto_entry.py` (1805), `main_async.py` (1443), `risk_manager.py` (1243), `auto_short.py` (1097) — LOC на 22.12 | высокий — живой цикл, отдельными коммитами + canary |
| Сузить `except` | **575** `except Exception` в 98 файлах (22.12, без tests/build/.venv; bare `except:` — 0) → точечные в критическом пути (вход/закрытие/SL). Из них `except Exception: pass` — **3** (было 85 на 12.11; самый опасный класс — так два месяца жил `ImportError: sync_db`) | весь репо (BLE001/S110 — осознанный контракт в `ruff.toml`) | средний — не убить 30-с цикл |

## → 10 (структура): симлинки + полная типизация

| Задача | Что | Риск |
|---|---|---|
| Убрать симлинк-структуру | `bybit_ws/*.py -> ../*.py` (**82 симлинка** + 21 реальный модуль на 22.12, всего 103 .py-файла) + root `__init__.py` в папке с дефисом ломают mypy/IDE/`grep -r` и дают GSC двойной счёт. Перенести код в `bybit_ws/`, один пакет | высокий — импорты, systemd, деплой |
| Полная типизация | Сейчас mypy покрывает **4 файла** (`pyproject.toml [tool.mypy] files`: `file_utils.py`, `config.py`, `state_db.py`, `api.py`; `follow_imports=skip`), `check_types.sh` — 0 ошибок; в CI не запускается. Расширить на ~110 модулей | низкий, но объёмно — после симлинк-фикса |

## Стратегия (не код-грейд — отдельный трек)

- **LSTM regime — МЁРТВ, переобучение по отдельной процедуре.** Заявленные «82.3%» не
  подтверждаются: `models/lstm_regime_features.json` → `val_accuracy 0.653` (обучено 02.08). Файла и каталога `models/` в репо нет на 22.12 — ссылка историческая, вердикт не меняется.
  За 22 дня режим принимал РОВНО два значения (`TRENDING_DOWN conf=41%` 4982 раза, `conf=42%`
  859) — залипание, не сигнал; `conf` не поднимается выше 42%, поэтому порог
  `BYBIT_REGIME_MIN_CONFIDENCE=60` математически = «гейт выключен». Кандидат 20.10 дал 0.384.
  Процедура: `bybit-ws-maintenance/references/lstm-regime-retrain-playbook.md`.
- **SHORT: убыточен на коротком окне, плюсовой на длинном.** `manual=0`, по стороне ЗАКРЫТИЯ
  (`trade_history.Buy`=SHORT, `Sell`=LONG): 30д — SHORT −$23/PF 0.80, LONG −$276/PF 0.17;
  90д — SHORT −$84/PF 0.75, LONG +$136/PF 1.24. «SHORT убыточен» как свойство — неверно;
  за последний месяц развалились ОБЕ стороны. Лечение — по данным, не по стороне.
- **`gridsignal-bot.py` — НЕ legacy: живой сервис** (`gridsignal-bot.service` active/running,
  симлинк из `~/.local/bin/`). Пункт «решить судьбу» закрыт: оставляем; `ruff.toml` исключает
  его из линта из-за 26 предсуществующих F821 — отдельная чистка.
- **mean_revert** за флагом `MEAN_REVERT_ENABLED=False` — осознанно выключен; решить судьбу
  (тест под флагом или удаление). Мелочь: константа продублирована в `main_async.py:79-80`.
- **Самообучение v11 (03.12): учить параметры/символы по бэктесту нельзя — ядро BB-grid OOS-убыточно.**
  Walk-forward: параметры −$443 против «среднего конфига», отбор символа Σ −$10 289. Эдж (если есть)
  живёт в live-фильтрах (MTF/orderbook/judge/correlation), которые paper-движок не моделирует —
  валидировать только live canary/shadow. Дизайн: `docs/self-learn-v11-backtest-first.md`.

## Мелочи (низкий приоритет)

- `main_async.py:79-80` — `MEAN_REVERT_ENABLED` объявлен дважды.
- `cycle_seconds=30`, heavy-цикл по логу 65с — **пункт закрыт замером 01.12**: период
  фактический `30.0с` (240с / 8 циклов по `/health.cycle_count`, `uptime/cycle_count` = 28.5с
  сразу после деплоя). Длительность цикла в `events.log` не пишется — мерить только через
  `/health`, команда: два запроса с паузой и деление прироста `cycle_count`.
- `events.log` — ротация ЕСТЬ (`alerts.py:80 _rotate_if_needed`, лимит 50 МБ, файлы
  `events.log.1/.2` на диске, замер 01.12). Пункт закрыт: не «без ротации», а «три файла
  по 50 МБ» — если захочется экономии диска, снижать лимит, а не добавлять ротацию.
- 103 таймаута `check_weekly_pumps`/сутки (поток живёт после таймаута — прикрыто
  `_PENDING_ENTRIES`, но не для всех шагов).

## Сделано 2026-11-11 (для контекста)

- Починен ложный диагноз `test_logic_integrity.py` («10 мёртвых модулей» — были живы, коллбек-паттерн).
- Удалён `main.py` (deprecation-заглушка) + симлинк.
- Подключён `mypy` (journal-контракт, 0 ошибок) + `check_types.sh`.
- Оценка кода: 6.5 → 7/10 → **8/10** (12.11, после T1/T2).
