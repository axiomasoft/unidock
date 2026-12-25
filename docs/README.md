# Документация fasynthes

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
| [5-уровневый каскад и движки](architecture/cascade-schemes.md) | `cpu-only` / `cpu-hybrid-agent` / `gpu-hybrid`, `EngineRegistry`, `EvidenceBundle`, результаты прогона |
| [Предметные модули (D12)](architecture/domain-modules.md) | Универсальное ядро vs переносимые модули смет/ТЗ поверх БД, `reference-snapshot/1` и двухуровневый компаратор |

## Хранение и протоколы (`internals/`)

| Документ | О чём |
|---|---|
| [Хранение в PostgreSQL 19](internals/database-storage.md) | ER-диаграмма, таблицы `001..010`, инварианты глубины/хэшей, `address/1`, доказательства и права |
| [Хранение сложных структур](internals/document-representation.md) | Как XLSX, XLS, DOCX, PDF/OCR, GSFX, ODS, GGE XML, TXT и архивы ложатся в `lib_part`/`lib_block`, сегментация строк |
| [Процессы и механики](internals/runtime-mechanics.md) | Приём D18, очередь и `reader-worker`, `reap`/`LoadShedder`, индекс/обход, `host.read`, доставка `event v1`, DR и G14–G17 |
| [Контуры обучения](internals/learning-pipeline.md) | `eligible_amendment`, охрана когорт D15, `bwrap` (Tesseract LSTM + Keras/LiteRT), `Registry`, Gradual Offloading и обучение D12 |
| [Математика и инварианты](internals/mathematics.md) | Аффинные матрицы `pdf_mpt`, модель `confidence`, Conformal Risk Control, `set_IoU`, Hamming drift, DAG, D15 |
| [Переходы G0–G17](internals/state-machine.md) | Транзакционные границы, порядок блокировок, идемпотентность, доставка и пост-коррекция G14–G17 |
| [Оценка и приёмка (D10/D15)](internals/evaluation-protocol.md) | Разделение семейств, двойная разметка, 60-семейный протокол D15 и условия остановки |

## Интеграция и API (`integration/`)

| Документ | О чём |
|---|---|
| [Подключение хост-приложения](integration/host-integration.md) | Как любое внешнее приложение подключает Docker-контейнер `fasynthes` через конфиги и D18, режимы перехода и откат |
| [API хоста (D18) и Wire v1](integration/host-api.md) | Чтение по квитанции (`host.read`), фрейминг Wire v1, правила передачи D18 и проверка прав |
| [Пакетная обработка](integration/batch.md) | Запуск `ops/batch.py` по каталогу или встроенному корпусу, формат выдачи и повтор |
| [Телеметрия хоста](integration/telemetry.md) | Контракт `host-telemetry/1`, расчёт `r_sha`, `r_fam`, `c_rev`, `r*` и `CPA` без ПДн |

## Справочник (`reference/`)

| Документ | О чём |
|---|---|
| [Схемы и миграции](reference/schemas.md) | JSON Schema (`v1/`, `v2/`, `host/v1/`, `reader/v1/`, `ocr/v1/`, `eval/`), миграции PostgreSQL 19 и SQL получателя |
| [Сводка готовности](reference/readiness.md) | Пред-альфа матрица профилей, проверенные пределы, закрытые функции и блокеры |
| [Команды и временные файлы](reference/commands.md) | Основные команды эксплуатации, проверки и правила работы с `tmp/` через `ops/scratch.py` |

## Смежные разделы репозитория

- [Главная README](../README.md) — краткий обзор и быстрый старт.
- [Бэклог задач](../backlog/README.md) — открытые задачи развития и приёмки.
- [Движки](../engines/README.md) — закреплённые lock-файлы, зависимости и скрипты подготовки движков.
- [Контрольный baseline](../benchmarks/baseline/README.md) — эталонные файлы для локальной регрессии.
