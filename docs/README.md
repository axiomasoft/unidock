# Документация unidock

Здесь находится **только актуальная документация пакета**, оформленная как сайт **VitePress** (`npm run docs:dev` / `npm run docs:build`). Стартовая страница — [index.md](index.md). В корне `docs/` хранятся только `index.md` и `README.md`; все тематические документы разнесены по пяти разделам.

## Начало работы (`getting-started/`)

| Документ | О чём |
|---|---|
| [Введение](getting-started/introduction.md) | Назначение пакета, границы ответственности, форматы и гарантии D00–D18 |
| [Быстрый старт](getting-started/quick-start.md) | Проверка окружения, запуск контейнеров, пакетный прогон, схемы каскада и VitePress |
| [Установка и эксплуатация](getting-started/installation.md) | Сборка Docker-образов, запуск, `FS_RUNTIME`, подключение хоста, резервное копирование и обновление |

## Архитектура (`architecture/`)

| Документ | О чём |
|---|---|
| [Обзор архитектуры](architecture/overview.md) | Состав поставки, границы каталогов, движение документа и двухслойная модель |
| [Стандарт структуры репозитория](architecture/repo-standard.md) | Роль каждого верхнеуровневого каталога, правила чистоты Python-пакетов и формат `backlog/{task}/` |
| [Путь документа и изоляция](architecture/pipeline.md) | `reader-worker` (`seccomp`/mmap), PDF `OCG`/`OCMD`/`/Annots`, 3 состояния OCR, Office/TXT/архивы, `event v1` |
| [Как разбираются документы (простыми словами)](architecture/document-analysis-guide.md) | Наглядная карта всех форматов, разбор 10–20-страничного перекошенного скана PDF, роль ИИ/Antigravity и усиление локальными моделями |
| [5-уровневый каскад и движки](architecture/cascade-schemes.md) | `cpu-only` / `cpu-hybrid-agent` / `gpu-hybrid`, `EngineRegistry`, `EvidenceBundle`, результаты прогона |
| [Предметные модули (D12)](architecture/domain-modules.md) | Универсальное ядро vs переносимые модули смет/ТЗ поверх БД, `reference-snapshot/1` и двухуровневый компаратор |

## Хранение и протоколы (`internals/`)

| Документ | О чём |
|---|---|
| [Хранение в PostgreSQL 19](internals/database-storage.md) | ER-диаграмма, таблицы схемы `fs` (`lib_ir_*`, `pol_tenant_gate`, `pol_stratum_certificate`, `pol_derived_lineage`, индексы и `CYCLE`-защита `015`), инварианты, `address/1` и права |
| [Хранение сложных структур](internals/document-representation.md) | Как XLSX, XLSB, ODS, XLS, DOCX, PDF/OCR (`hayro-syntax`, `transform/2`, `tsr-grid/1`), нейтральный GSFX, TXT и архивы ложатся в БД |
| [Процессы и механики](internals/runtime-mechanics.md) | Приём D18, очередь и песочницы `reader-worker`/`pdf-render-worker`, `reap`/`LoadShedder`, индекс/обход, `host.read`, доставка `event v1`, DR и G14–G17 |
| [Контуры обучения](internals/learning-pipeline.md) | `eligible_amendment`, охрана когорт D15, Контур A `bwrap` (`MultiTaskCellCriticV2` FP32) + Контур B GPU (`PP-OCRv6` LoRA от `v0`), `Exact Unlearning` и D12 |
| [Математика и инварианты](internals/mathematics.md) | `transform/2` (`crates/doc-geom`), 4-уровневый верификатор `Q`/HC4/`CP-SAT`/`SCIP`, `Mondrian Cluster-LTT`, `GRC`, `e-CUSUM`, DAG, D15 |
| [Переходы G0–G17](internals/state-machine.md) | Транзакционные границы, 3-уровневые advisory-locks (`011`), идемпотентность, доставка и пост-коррекция G14–G17 |
| [Оценка и приёмка (D10/D15)](internals/evaluation-protocol.md) | Разделение семейств, слепое ядро (`25–30%`), 4-канальный `IAA`, `CR-StratPPI++`, `Betting E-Process`, 10 мутантов и `release-quality-passport/1` |

## Интеграция и API (`integration/`)

| Документ | О чём |
|---|---|
| [Подключение хост-приложения](integration/host-integration.md) | Как любое внешнее приложение подключает Docker-контейнер `unidock` через конфиги и D18, режимы перехода и откат |
| [API хоста (D18) и Wire v1](integration/host-api.md) | Чтение по квитанции (`host.read`), фрейминг Wire v1, правила передачи D18 и проверка прав |
| [Пакетная обработка](integration/batch.md) | Запуск `ops/batch.py` по каталогу или встроенному корпусу, формат выдачи и повтор |
| [Телеметрия хоста](integration/telemetry.md) | Контракт `host-telemetry/1`, расчёт `r_sha`, `r_fam`, `c_rev`, `r*` и `CPA` без ПДн |

## Справочник (`reference/`)

| Документ | О чём |
|---|---|
| [Реестр таблиц и крейтов](reference/component-status.md) | Статус каждого компонента, область применения и ссылка на потребителя |
| [Схемы и миграции](reference/schemas.md) | JSON Schema (`v1/`, `host/v1/`, `reader/v1/`, `ocr/v1/`, `ocr/v2/`, `eval/v1/`, `domain-module/v2/`, `providers/v1/`, `learning/v1/`), [опись миграций](../migrations/pg19/SHA256SUMS) и SQL получателя |
| [Сводка готовности](reference/readiness.md) | Пред-альфа матрица профилей, проверенные пределы, закрытые функции и блокеры |
| [Команды и временные файлы](reference/commands.md) | Основные команды эксплуатации, проверки и правила работы с `tmp/` через `ops/scratch.py` |

## Смежные разделы репозитория

- [Главная README](../README.md) — краткий обзор и быстрый старт.
- [Desktop GUI-клиент](../apps/client/README.md) — независимый клиент `apps/client` на Rust + `cpui` для сверки эталонов и управления через `/v1/review/*` и `/v1/control/*`.
- [Эталонные слепки корпуса](../corpus/snapshots/README.md) — регрессионный набор `reference-snapshot/1` (`status=gold_verified` — историческая отметка, `cohort=validation`) и правила ручного подтверждения.
- [Бэклог задач](../backlog/README.md) — открытые задачи развития и приёмки.
- [Движки](../engines/README.md) — закреплённые lock-файлы, зависимости и скрипты подготовки движков.
- [Контрольный baseline](../benchmarks/baseline/README.md) — эталонные файлы для локальной регрессии.
