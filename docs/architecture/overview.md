# Архитектура unidock

[Документация](../README.md) · [Стандарт структуры](repo-standard.md) · [Установка](../getting-started/installation.md) · [API хоста](../integration/host-api.md) · [Схемы и миграции](../reference/schemas.md)

`unidock` — автономный, **независимый от конкретных хостов** Docker-пакет приёма, разбора и адресуемого хранения документов. Он хранит собственную неизменяемую копию оригинала, составляет опись частей, извлекает наблюдения с устойчивыми адресами (целевой формат — сжатые блоки `zstd1` в PostgreSQL 19 по D03) и явно фиксирует пропуски. Репозиторий не содержит интеграций с внешними приложениями: наоборот, любое приложение хоста подключает контейнер `unidock` через конфигурацию и протокол D18, а предметный анализ (сметы, договоры, закупки, права, публикация) выполняет на своей стороне.

## Контур исполнения

В поставку входят два постоянных сервиса Docker Compose без внешней сети:

1. **`app` (`unidock` + `reader-worker` + `pdf-render-worker` + `libarchive`)** — Rust-координатор и изолированные процессы чтения и рендера PDF (`libarchive` входит в образ для потоковой распаковки). Бинарники `reader-worker` и `pdf-render-worker` работают без прав на PostgreSQL, сеть и пути хоста (`SECCOMP_RET_KILL_PROCESS`, Landlock, `memfd_create` + `F_ADD_SEALS`, `close_range`, лимиты памяти и времени по D17).
2. **`db` (PostgreSQL 19 UTF8)** — закрытый Unix-сокет без опубликованных TCP-портов. Хранит опись, слепки, блоки наблюдений, поисковый индекс, задания, журнал доставок и историю миграций.

Данные разнесены по отдельным постоянным томам: база PostgreSQL, неизменяемые оригиналы, независимые журналы и состояние политики доступа.

## Поток обработки документа

```mermaid
flowchart LR
    H["Хост (локальный клиент или Agelto)"] --> I["host.ingest (Unix-сокет, D18)"]
    I --> O["Неизменяемый оригинал + редакция в PG"]
    O --> W["Изолированный reader-worker"]
    W --> S["Неизменяемый слепок и блоки (json1/zstd1)"]
    S --> R["host.read / поиск / полный обход"]
    R --> D["Транзакционная доставка (event v1)"]
    D --> A["Независимый ACK получателя"]
```

- Квитанция `host.ingest` подтверждает сохранение версии оригинала; готовность слепка проверяется отдельно (`host.read` возвращает `pending`, `failed`, `page` или `item`).
- Права, эпоха политики и запреты перепроверяются на каждой странице выдачи и перед любым зависимым действием (D04).
- Обновление читателя создаёт новый слепок; старые адреса сохраняются.

## Границы репозитория

| Каталог | Роль | Входит в Docker-образ |
|---|---|---|
| `crates/` | Библиотеки Rust, включая `model`, `reader-api`, `core` (чистая логика без I/O/SQL/HTTP: `blocks`, `build`, `cap_alloc`, `extensions`, `failpoints`, `formula_audit`, `hardening`, `local`, `net_policy`, `numbers`, `ocr_plan`, `projection`, `routing`, `search_tech`, `shredding`, `sim`), `pg` (`storage/`, `catalog/`, `policy/`, `search/`, `local/`, `lab/`), `process`, `io`, `readers` | Через бинарники, кроме резервных [пакетов](../reference/component-status.md) |
| `bins/` | Исполняемые цели: `unidock` (сервис и CLI), `reader-worker` (изолированный читатель), `pdf-render-worker` (изолированный одноразовый рендер PDF) | Да |
| `apps/` | Изолированные desktop GUI-клиенты ([apps/client/](../../apps/client/README.md) — отдельный Cargo-workspace на `cpui`, только `/v1/review/*` и `/v1/control/*`, без прямого доступа к PG19 и `extensions/`) | Нет |
| `migrations/` | Чистые DDL-миграции PostgreSQL 19 ([опись миграций](../../migrations/pg19/SHA256SUMS), append-only + CYCLE и cross-tenant lineage RLS в `015_perf_indexes_and_lineage_guards.sql`), скрипты установки (`install/`), базовые сиды (`seeds/`) и эталонный SQL получателя (`consumer/`) | Да (`pg19/`, `install/`) |
| `schemas/` | Единственный источник JSON Schema (`v1/`, `host/v1/`, `reader/v1/`, `ocr/v1/`, `ocr/v2/`, `eval/v1/`, `domain-module/v2/`, `providers/v1/`, `learning/v1/training-spec.json`) и [опись схем](../../schemas/SHA256SUMS) | Да (из `schemas/SHA256SUMS`) |
| `adapters/` | Чистые Python-пакеты: клиент и SDK хоста (`host/`, проекции в `host/projections/`), нейтральные API `/v1/review/*` и `/v1/control/*` (`host/review/`), SDK предметных модулей D12 (`extensions/`: `BaseDomainModule`, `ExecutionContext`, `lexers`, `grounding`, `weights_store`, `linear_head`, `verification_base`, верификатор `seed.sql`), чистый ациклический OCR-пакет (`ocr/`: `contracts` → `engines` [`ModelBundleLoader`, `ManifestOnnxRuntime`] → `geometry` → `detection` [`TableDetectionOrchestrator`] → `verification` → `verifier` → `arbitration` → `pipeline` → `assembly` → `cascade` → `service`; `ocr/layout/` удалён), пакетное чтение (`batch/`), провайдеры (`providers/`: `AgentFacade`, `AgentRouter`, `TaskRegistry`, `MediaArtifact`, `drivers/{agy,codex,http_vlm,local_gpu}`, `transports/`, `billing`, `identity_monitor`) и `adapters/wire.py` | Нет |
| `extensions/` | Автономные подключаемые предметные модули D12 (`estimates/`, `tz/`, `procurement_reconcile/`) на `BaseDomainModule` со своими `schema.json`, `model.json`, `seed.sql`, `ruff.toml` и отдельными весами (`weights_dir`) вне ядра | Нет |
| `engines/` | [Манифесты, lock-файлы, зависимости и скрипты подготовки движков](../../engines/README.md) (`tesseract/`, `ocr/`, `geometry/`, `tsr/`, `stitching/`, `paddle-ocr/`, `learning/`, `math-solver/`, `vlm-gpu/`, legacy `deepseek-ocr/`) | Нет |
| `specs/` | Формальные спецификации Quint (`core_safety.qnt`, `core_safety.cfg`, `fault_profiles.json`, `itf/`) | Нет |
| `deploy/`, `ops/` | Dockerfile (вкл. multi-stage `Dockerfile.bridge`), Compose, профили `deploy/profiles/`, `deploy/demo-paths.json`, скрипты сборки, запуска, демонстрации, пакетного чтения, резервирования и `supervisor/` | Конфигурация сборки |
| `tools/` | Чистые Python-инструменты оценки, хаос-генерации, единой ML-платформы обучения (`learning/`: `TrainerRegistry`, `ModelFamilyPlugin`, `TrainingSpec v1`, `PromotionGate`, персистентные отзывы и exact unlearning) и безопасности (`security/`: `sandbox_cga`, `audit`, `check_spec_sync`), а также `chaos_gen/`, `eval/`, `audit_stitching_deps.py`, `progress.py` | Нет |
| `docs/` | Актуальная документация пакета (VitePress, 5 тематических разделов) | Нет |
| `tests/` | Корневые входные скрипты (`verify*.sh`, `cluster.sh`, `check_repo.py`), юнит-тесты (`unit/`, вкл. `test_ci_contract.py` и `test_deploy_security.py`), живые верификаторы (`verify/`), а также `integration/` (вкл. `sql/benchmark.sql`), `migration/`, `shadow/`, `fixtures/` | Нет |
| `benchmarks/` | Структурированные стенды (`corpus/`, `office/`, `ocr/`, `storage/`), `sql/` и [контрольный baseline](../../benchmarks/baseline/README.md) | Нет |
| `backlog/` | Открытые задачи развития и приёмки ([backlog/README.md](../../backlog/README.md)) | Нет |
| `corpus/` | Регрессионный архив (`archive/`) и сжатые слепки `reference-snapshot/1` ([corpus/snapshots/](../../corpus/snapshots/README.md) + `SHA256SUMS`); распаковка и `corpus/runs/` исключены из Git | Нет |

## Ключевые ограничения текущего состояния

- Продуктовый клиент работает с 11 цифровыми форматами (`XLSX`/`XLSM`/`XLSB`/`ODS`/`XLS`/`DOCX`/`DOC`/`RTF`/`XML`/`TXT` и нейтральным ZIP+XML/TXT `gsfx`) в пределах учебного профиля D17 (вход до 12 МиБ, раскрытие до 16 МиБ, 256 элементов, 30 с активного обмена, до 55 с с ожиданием).
- Штатное включение PDF/OCR, внешних вызовов моделей и рабочего переключения хост-приложений закрыто до выполнения условий D00, D07, D09, D10, D11, D14, D15 и G13 (см. [сводку готовности](../reference/readiness.md) и [бэклог](../../backlog/README.md)).
- Продакшен-бинарник `unidock` (крейт `unidock-cli`) собирается без `lab`/`FS_LAB`, `ocr-trial` и команд инъекции сбоев (`lose`/`lose-read` закрыты feature-флагом `fault-injection`; тестовый раннер вынесен в `unidock-lab-harness` под `--features lab`). Межмодульные коды ошибок типизированы через `unidock_model::Error`.
- Границы пакетов и CI-ворота закреплены в `tests/check_repo.py` (динамическая проверка `engines/*/SHA256SUMS`, лимит `<= 500` строк на production `.rs` и shrink-only бюджет `unsafe`), `tests/unit/test_package_boundary.py` (самосужающийся ratchet сложности вкл. `extensions/`, запрет `sys.path.insert`/инвертированных импортов/доменных утечек), `tests/unit/test_deploy_security.py` и строгих CI-джобах `.github/workflows/{ci,ci-*,deep-checks}.yml` (`python-quality`, `rust-client`, `shell-and-containers`, fail-closed `supply-chain`, реальные Quint/Kani/Miri в `deep-checks`).
- Целевой конвейер чтения — **5-уровневый гибридный каскад с подключаемыми движками**: `cpu-only`, `cpu-hybrid-agent` и `gpu-hybrid` (офлайн vLLM-пара `PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct` в `engines/vlm-gpu/`, устаревший `DeepSeek-OCR-2` выключен, точечная эскалация `Blind-First` `EvidenceBundle` в AGY/Codex).

## Универсальное ядро синтеза и подключаемые предметные модули (`D12`)

Архитектура разделяется на два независимых слоя:

1. **Ядро `unidock` (универсальный синтез в БД):** читатели, OCR и каскад не содержат предметного хардкода (смет, договоров, ТЗ). Их задача — полно и адресуемо сохранить в PostgreSQL 19 всё содержимое документа (шапки, боковики, таблицы, объединения, сноски, скрытые слои, чертежи, координаты).
2. **Подключаемые предметные модули (`D12` Domain Extensions):** переносимые пакеты поверх `host.read`/мостов БД, которые читают полный синтезированный документ (включая 500+ страниц, перепутанные страницы и несколько сущностей в одном файле), могут нести собственную дообучаемую модель и оркестрируются агентом (модуль смет, модуль технических заданий и т.д.).

Оценка ведётся раздельно: (1) полнота универсального синтеза против архива полных эталонных слепков `reference-snapshot/1` (двухуровневый компаратор: координаты/топология независимо от порядка + агент-арбитр только на серую зону) и (2) точность каждого предметного модуля поверх БД.

## Навигация по архитектурным решениям (D00–D18)

Централизованного файла решений больше нет — все принятые решения `D00–D18` закреплены непосредственно в тематических разделах документации:

| Решения | Тематический документ | Ключевые положения |
|---|---|---|
| D00, D18 | [Подключение хоста](../integration/host-integration.md), [API хоста](../integration/host-api.md) | Единственный межпроектный вход — `D18` через Unix-сокет; локальный режим без сети по умолчанию; `Proxyma` и `BrowseHub` исключены |
| D01, D02, D03, D05 | [Хранение в PostgreSQL 19](../internals/database-storage.md) | Rust по [rust-toolchain.toml](../../rust-toolchain.toml) (`unidock`, `reader-worker`, `libarchive`), PG 19 UTF8 без TCP-портов, неизменяемая копия оригинала, блоки `json1`/`zstd1`/`png1`, поиск и полный обход описи |
| D04, D07, D08, D14 | [Переходы G0–G17](../internals/state-machine.md) | Fail-closed проверка прав и эпохи, один владелец попытки (`max_retries=0`), транзакционная доставка `event v1`, учёт в единицах `USD-8` и `launch` для подписочных CLI |
| D06, D11, D16 | [Путь документа и изоляция](pipeline.md), [5-уровневый каскад](cascade-schemes.md) | Раздельное хранение наблюдений/гипотез/заключений, opt-in адаптеры провайдеров (без автопереключения на платные), pure-Rust `hayro-syntax 0.7.2` Gatekeeper + `pdf-render-worker` (`lopdf 0.48` только в тестах) |
| D09, D13 | [Сводка готовности](../reference/readiness.md) | Теневой перенос и откат, удержание `keep` по умолчанию и отключение физического удаления до подписания `E14` |
| D10, D15 | [Оценка и приёмка](../internals/evaluation-protocol.md) | Барьеры качества выпуска, 71 вход локальной регрессии, закрытая 60-семейная выборка с разделением по `family_id` |
| D12 | [Предметные модули](domain-modules.md) | Автономные модули в `extensions/<name>/` поверх БД без хардкода в ядре, только сужение допуска (`narrowing_only`) |
| D17 | [Путь документа и изоляция](pipeline.md) | Изолированный `reader-worker` (вход ≤ 12 МиБ, оригинал/раскрытие ≤ 16 МиБ, 256 элементов, 256 МиБ адресного пространства, 30 с активного обмена, до 55 с с ожиданием) |
