# Схемы и миграции

[Документация](../README.md) · [Архитектура](../architecture/overview.md) · [API хоста](../integration/host-api.md)

Все поставляемые JSON Schema перечислены в [schemas/SHA256SUMS](../../schemas/SHA256SUMS) и проверяются на этапе сборки (`ops/build.sh`) и в `./tests/verify.sh`.

## JSON Schema

### Протокол хоста (`schemas/host/v1/`, D18)

| Схема | Назначение |
|---|---|
| [schemas/host/v1/host-ingest.json](../../schemas/host/v1/host-ingest.json) | Запрос `host.ingest` и `host.status` с происхождением, цепочкой вхождения и ACL |
| [schemas/host/v1/host-response.json](../../schemas/host/v1/host-response.json) | Квитанция приёма и ответа статуса |
| [schemas/host/v1/host-read.json](../../schemas/host/v1/host-read.json) | Запрос и ответы `host.read` (`pending`, `failed`, `page`, `item`) |
| [schemas/host/v1/feedback.json](../../schemas/host/v1/feedback.json) | Регистрация исправления (G14–G17) |
| [schemas/host/v1/evaluation.json](../../schemas/host/v1/evaluation.json) | Независимый обмен для оценки качества |
| [schemas/host/v1/telemetry.json](../../schemas/host/v1/telemetry.json) | Агрегированная телеметрия эффективности хоста (`host-telemetry/1`) |
| [schemas/host/v1/review-api.json](../../schemas/host/v1/review-api.json) | Нейтральный Review/Inspection API `/v1/review/*` (`review-list/1`, правки и перевод `silver`/`gold_verified`/`disputed`) |
| [schemas/host/v1/control-api.json](../../schemas/host/v1/control-api.json) | Нейтральный Control API `/v1/control/*` для `apps/client` (аудит корпуса, профили `tools-config/2`, матрица бенчмарков, статус обучения) |

Четыре базовых контракта (`host-ingest.json`, `host-response.json`, `host-read.json`, `address.json`) дополнительно закреплены контрольными суммами в [tests/unit/test_package_boundary.py](../../tests/unit/test_package_boundary.py).

### События, адреса, OCR и оценка

- **`schemas/v1/`**: `ack.json`, `active-projection.json`, `address.json`, `answer.json`, `block.json`, `candidate.json`, `cell.json`, `envelope.json`, [event.json](../../schemas/v1/event.json), `gap.json`, `inventory.json`, `local-answer.json`, `receipt.json`, `response.json`, `task.json`, `transform.json`, `transform-dag.json`.
- **`schemas/reader/v1/`**: `probe.json`, `selection.json`, `stream.json` — контракт взаимодействия с изолированным `reader-worker`.
- **`schemas/ocr/v1/`**: [observation.json](../../schemas/ocr/v1/observation.json), `tsr-grid.json`, `vlm-slot.json`, `vlm-slot-batch.json`, `math-graph.json`, `math-audit.json`, `calibration-certificate.json`.
- **`schemas/ocr/v2/`**: `observation.json` (`urn:unidock:ocr:observation:2`).
- **`schemas/eval/v1/`**: [protocol.json](../../schemas/eval/v1/protocol.json) (машиночитаемый протокол D15), [reference-snapshot.json](../../schemas/eval/v1/reference-snapshot.json), `release-quality-passport.json`, [visual-page.json](../../schemas/eval/v1/visual-page.json) и `semantic-verdict.json`.
- **`schemas/domain-module/v2/`**: `contract.json` (`urn:unidock:domain-module:contract:2`).
- **`schemas/providers/v1/`**: [tools-config.json](../../schemas/providers/v1/tools-config.json) (`tools-config/2`) и [cell-transcribe.json](../../schemas/providers/v1/cell-transcribe.json).
- **`schemas/learning/v1/`**:
  - [training-spec.json](../../schemas/learning/v1/training-spec.json) — `TrainingSpec v1` для единой ML-платформы `tools/learning/`;
  - [storage-layout.json](../../schemas/learning/v1/storage-layout.json) — `learning-storage-layout/1` для отдельного каталога `learning/` (`cohorts/`, `models/`, `datasets/`, `workspace/`, `backups/`, `cache/`);
  - [dataset-envelope.json](../../schemas/learning/v1/dataset-envelope.json) — общая D15-обёртка датасета (`learning-dataset-envelope/1`, запрещающая `validation`/`holdout`);
  - [backup-manifest.json](../../schemas/learning/v1/backup-manifest.json) — `learning-backup-manifest/1` (поддерживает `scope: "all" | "model-family"`);
  - схемы хранения датасетов по семействам моделей: [datasets/critic-v2.json](../../schemas/learning/v1/datasets/critic-v2.json), [datasets/tsr-edges.json](../../schemas/learning/v1/datasets/tsr-edges.json), [datasets/calibration.json](../../schemas/learning/v1/datasets/calibration.json), [datasets/l1-lora.json](../../schemas/learning/v1/datasets/l1-lora.json).

## Миграции PostgreSQL 19

Полный список и порядок миграций задаёт [опись миграций](../../migrations/pg19/SHA256SUMS). Ниже описаны основные этапы. Применение таблиц в коде показано в [реестре](component-status.md).

| № | Файл | Содержание |
|---|---|---|
| 001 | `001_lib.sql` | Домены (`ident`, `digest`), 19 таблиц `lib_*` (включая `lib_tenant_blob`) и базовые помощники (`demand`, `protect`, `guard`, `path_ok`) |
| 002 | `002_wrk.sql` | Домен `units` и 17 таблиц `wrk_*` (выполнение, биллинг, доставка событий с `quality.changed`, `UNLOGGED` `wrk_ocr_staging`) |
| 003 | `003_pol.sql` | 10 таблиц `pol_*`, триггеры политик, удержаний, D12 (`pol_extension_registration`, `pol_history`, `rollback_policy`), `invalid_output` и `readable` |
| 004 | `004_hst.sql` | 2 таблицы `hst_*`, view `host_refs` и `SECURITY DEFINER`-функции D18 (`host_status`, `receive_bound`) |
| 005 | `005_srch.sql` | 10 таблиц `srch_*`, `ru_unaccent`, `pg_trgm`/`trgm_key`, `srch_observation_number` (`NOT VALID` → `VALIDATE CONSTRAINT`), секционированный staging `srch_entry_stage` и `start_scan` |
| 006 | `006_rev.sql` | 6 таблиц `rev_*` (исправления, допуски, происхождение обучения) и view `eligible_amendment` |
| 007 | `007_library_tx.sql` | Триггеры неизменяемости и транзакционные функции библиотеки и аренды заданий |
| 008 | `008_analysis_tx.sql` | Транзакции анализа, биллинга, наблюдений и шагов обхода описи |
| 009 | `009_operations.sql` | Служебные операции, квоты, сборка просроченных аренд и явные права RBAC |
| 010 | `010_pending_read.sql` | Представление `fs.pending_read` для очереди чтения |
| 011 | `011_gate_advisory_pitr_rls.sql` | 3-уровневые advisory-locks (`ns=1→2→3→99`) вместо синглтона `lib_gate FOR SHARE/UPDATE`, `pol_tenant_gate`, PITR-защита (`incarnation_id`, `last_timeline_id`, `acl_epoch`), `FORCE RLS`, `security_invoker` views |
| 012 | `012_ir_overlays_graph_search.sql` | Гибридный IR (Вариант C): `lib_ir_node`, `lib_ir_edge`, `lib_ir_overlay`, `lib_ir_raster_ref` (16-way hash), `lib_page_summary`, запрет новых `png1` и `json1 > 2000 B` в `lib_block`, поиск `PG_UNICODE_FAST`/`dict_int`/`fs.ru_tech`/`confusable_key`/СИ |
| 013 | `013_pol_calibration_cert.sql` | `fs.pol_stratum_certificate` (сертификаты `Mondrian Cluster-LTT`, строгий `CHECK` достаточности семейств, переходы дрейфа `e-CUSUM`) |
| 014 | `014_pol_derived_lineage.sql` | `fs.pol_derived_artifact`, `fs.pol_derived_lineage` (W3C PROV-DM DAG), `FORCE RLS`, `fs.v_valid_artifacts`, кэш `K_schema` |
| 015 | `015_perf_indexes_and_lineage_guards.sql` | 10 операционных/revocation-индексов, PG 19 `CYCLE`-проверки DAG, триггер кросс-тенантной целостности lineage и усиленная политика `FORCE RLS` `tenant_rev_isolation` |
| 016 | `016_snapshot_lifecycle_gc.sql` | Состояния снимков, сроки хранения и очистка заменённых снимков |
| 017 | `017_epoch_transfer_and_abort.sql` | Перенос эпохи начатой сборки и её явное прерывание |

Вспомогательные скрипты первичной установки и проверки лежат в `migrations/install/`: `database.sql`, `history.sql`, `permissions.sql`, `validate.sql`.

### Сиды (`migrations/seeds/` и `extensions/*/seed.sql`)

Идемпотентные сиды отделены от DDL-миграций и от предметной логики ядра:

- `migrations/seeds/001_policy_baseline.sql` — предметно-нейтральная базовая запись `pol_version`.
- `extensions/estimates/seed.sql`, `extensions/tz/seed.sql` и `extensions/procurement_reconcile/seed.sql` — регистрация D12-расширений внутри соответствующих независимых модулей `extensions/`.
- Применение выполняется раннером `python3 -B -m ops.seed --socket /path/to/pg [--with-extension extensions/estimates --with-extension extensions/tz]`.

### SQL получателя

- [migrations/consumer/inbox.sql](../../migrations/consumer/inbox.sql) — эталонная транзакция фиксации входящего события v1 и эффекта на стороне получателя (D08).
- `migrations/consumer/revise.sql` — проверка и применение пересмотра (встраивается при компиляции в `crates/pg/src/catalog/delivery.rs`).

## Правила версионирования и совместимости

1. Все опубликованные миграции неизменяемы. Изменение схемы БД добавляется новым файлом `NNN_name.sql` без внешней транзакции и команд `psql`, с добавлением строки SHA-256 в конец `migrations/pg19/SHA256SUMS`.
2. Несовместимое изменение контракта хоста требует новой версии схемы и параллельного окна перехода с тестом отката.
3. Изменение любого JSON из `schemas/SHA256SUMS` требует обновления описи и проверки совместимости старого клиента.
4. Переход на новый формат блоков (например, `zstd1` по D03) обязан сохранять чтение всех прежних адресов.
