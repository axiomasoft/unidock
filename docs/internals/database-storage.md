# Хранение в PostgreSQL 19

База данных `unidock` работает в схеме `fs` на **PostgreSQL 19 UTF8** (проверка версии и кодировки выполняется в самой миграции `001_lib.sql`). Все таблицы имеют доменные префиксы (`lib_`, `wrk_`, `pol_`, `hst_`, `srch_`, `rev_`) и находятся в одном домене доверия; наружные TCP-порты не публикуются — связь идёт через закрытый Unix-сокет.

## Базовые домены

- `ident`: `text COLLATE "C" CHECK (octet_length(VALUE) BETWEEN 1 AND 160)` — строгие ASCII-идентификаторы для ключей, пространств, частей, якорей и причин пропусков.
- `digest`: `bytea CHECK (octet_length(VALUE) = 32)` — бинарный SHA-256.
- `units`: `numeric CHECK (VALUE BETWEEN 0 AND 999999999999999999999999 AND VALUE = trunc(VALUE))` — целые единицы резерва и биллинга (домен `wrk_`).

## ER-диаграмма ядра

```mermaid
erDiagram
    lib_document ||--o{ lib_revision : "version_no"
    lib_blob ||--o{ lib_replica : "physical copies"
    lib_blob ||--o{ lib_revision : "sha"
    lib_revision ||--o{ lib_revision : "parent / depth"
    lib_revision ||--o{ lib_acquisition : "source + delivery_key"
    lib_document ||--o{ lib_tag : "namespace + label"
    lib_handler ||--o{ lib_snapshot : "reader spec"
    lib_revision ||--o{ lib_snapshot : "immutable builds"
    lib_revision ||--o| lib_head : "active snapshot"
    lib_snapshot ||--o{ lib_part : "ordinal"
    lib_part ||--o{ lib_block : "n, codec, sha256"
    lib_block ||--o{ lib_anchor : "ref"
    lib_anchor ||--o{ lib_link : "src/dst alignment"
    srch_generation ||--o{ srch_entry : "index cut"
    lib_anchor ||--o{ srch_entry : "fragment"
```

## Слои данных и инварианты

### 1. Оригиналы и генеалогия (`lib_document`, `lib_revision`, `lib_blob`, `lib_tenant_blob`, `lib_replica`, `lib_acquisition`, `lib_tag`)

- **`lib_blob`:** дедуплицируемое хранилище метаданных файла (`sha` PK, `bytes >= 0`, `blocked`). Физические копии учитываются отдельно в **`lib_replica`** (`managed`/`pin`, `held`/`lost`/`retiring`/`removed`, `retain_to`, `verified_at`).
- **`lib_tenant_blob`:** раздельная изоляция блобов по `(tenant, sha)` для взаимно недоверенных тенантов (защита от Harnik side-channel дедупликации по `D04`).
- **`lib_revision`:** строгая древовидная иерархия вхождений (прямой документ и вложения архивов). Инвариант ацикличности гарантируется на уровне СУБД **без триггеров**:
  ```sql
  depth smallint NOT NULL CHECK (depth BETWEEN 0 AND 32),
  parent_depth smallint GENERATED ALWAYS AS ((depth - 1)::smallint) STORED,
  FOREIGN KEY (parent, parent_depth) REFERENCES lib_revision(rev, depth),
  CHECK ((parent IS NULL) = (depth = 0) AND (entry_no IS NULL) = (depth = 0))
  ```
  Любой цикл или «перепрыгивание» глубины физически невозможны даже при массовом `INSERT`.
- **`lib_acquisition(source, delivery_key)`:** отделяет факт получения от содержимого и от `lib_revision`. Несколько процессов хоста или агента могут работать в одной БД без смешения прав, группируя документы через **`lib_tag(namespace, label, visibility)`**.

### 2. Слепки и адресуемые блоки (`lib_handler`, `lib_snapshot`, `lib_head`, `lib_part`, `lib_block`)

- **`lib_handler`:** реестр зарегистрированных обработчиков (`reader`, `profile`, `verifier`, `source`, `executor`) с состоянием `staged | enabled | draining | disabled` и закреплённым `spec` (SHA-256 манифеста).
- **`lib_snapshot`:** неизменяемый результат разбора конкретной пары `(rev, reader)`. Состояние `sealed` требует ненулевых `manifest` и `inventory_proof`, а при `inventory = 'partial'` обязательно указывает `reason`.
- **`lib_head`:** указатель на активный `lib_snapshot` для новых запросов. Старые адреса всегда содержат собственный `snap` и продолжают читаться после обновления читателя.
- **`lib_part`:** логическая часть документа (лист книги, страница PDF, слой `ocr1`, вложение, `member`). Строгие инварианты:
  - `state = 'stored'` ⇔ `blocks > 0`;
  - `state = 'empty'` ⇔ `blocks = 0` и `reason IS NOT NULL`;
  - `state = 'gap'` ⇒ `reason IS NOT NULL`.
- **`lib_block`:** неделимая единица хранения и хэш-проверки:
  - `codec IN ('json1', 'zstd1', 'png1')`;
  - `raw_size BETWEEN 1 AND 1048576` (до 1 МиБ), `octet_length(body) BETWEEN 1 AND 1100000`;
  - `ALTER TABLE lib_block ALTER COLUMN body SET STORAGE EXTERNAL;` — отключает двойное сжатие TOAST для уже сжатых `zstd1`/`png1`;
  - `CHECK (sha256(body) = packed_sha)`;
  - для несжатых кодеков `CHECK (codec = 'zstd1' OR (raw_sha = packed_sha AND raw_size = octet_length(body)))`;
  - **политики записи `012_ir_overlays_graph_search.sql`:** `lib_block_no_new_png1` запрещает новые `png1` в `lib_block` (все новые растры идут в `lib_blob` + `lib_ir_raster_ref`), `lib_block_json1_inline_limit` ограничивает новые inline `json1` до `<= 2000` байт;
  - **сжатое хранение `zstd1` (`D03`, `EXP-5`)**: кодирование/декодирование реализовано в `crates/pg/src/storage/blocks.rs` (`BlockCodec::{Json1, Zstd1}`, `decode_block`, `put_with_codec`) с выбором через `FS_RUNTIME.block_codec` и полной обратной совместимостью чтения всех прежних адресов `json1`. Ограничение распаковки защищает от zip/zstd-бомб.

### 3. Якоря, выравнивание и поиск (`lib_anchor`, `lib_link`, `srch_*`)

- **`lib_anchor(snap, ref)`:** редкие точки входа в конкретный `lib_block(snap, part, n)` с JSON-локатором. Селектор внутри блока проверяется декодером при чтении.
- **`lib_link(src, a, dst, b, relation, method, certainty)`:** граф связей между якорями (в том числе выравнивание версий OCR `alignment_link` / `alignment_split` / `alignment_merge` из `adapters/common/alignment.py`) с проверкой `CHECK (certainty BETWEEN 0 AND 1)`.
- **`srch_generation` и `srch_entry` (`005_srch.sql`):** версионируемый производный поисковый индекс (`building | published | retired`) с привязкой каждого фрагмента обратно к `lib_anchor(snap, ref)`. Включает:
  - русскую морфологию **`fs.ru_unaccent`** (`unaccent` + `ё→е` + `pg_catalog.russian_stem`);
  - триграммный поиск **`pg_trgm`** поверх локаленезависимого ключа `fs.trgm_key` (работает для кириллицы даже в БД с `LC_CTYPE=C`);
  - нормализованный числовой индекс **`fs.srch_observation_number (NUMERIC)`** для русских десятичных запятых, пробелов/NBSP и размерностей (`600,00`, `1 200,50`, `600×400`) с zero-downtime проверкой `NOT VALID` → `VALIDATE CONSTRAINT obs_num_lexeme_len`;
  - перекрывающиеся окна **`fs.srch_part_chunk`** на стыках блоков внутри части (сбрасываются при встрече с запрещённым якорем);
  - секционированную по `gen` таблицу **`fs.srch_entry_stage`** с `SECURITY DEFINER`-функциями `attach_search_stage`/`drop_search_stage` (партиции `fs.srch_entry_stage_g<gen_id>`);
  - ранжирование **`ts_rank_cd`** + `word_similarity` + буст точного числового совпадения и группировка по `lib_acquisition.source` / `lib_tag(namespace, label)`.

### 4. Расширения `D12`, массовый staging, сиды и forward-compatible JSON

- **Политики и D12 (`003_pol.sql`):** реестр расширений `fs.pol_extension_registration` (`narrowing_only = true`), append-only журнал `fs.pol_history`, `fs.pol_version` и функция `fs.rollback_policy(...)`, которая при откате политики **строго повышает `lib_gate.epoch`** и отзывает активные `pol_release_vote`.
- **Массовый поток (`002_wrk.sql`, `005_srch.sql`):** `UNLOGGED` таблица `fs.wrk_ocr_staging` (очистка через `TRUNCATE`) и секционированная по `gen` таблица `fs.srch_entry_stage`.
- **Раздельные сиды:** предметно-нейтральный `migrations/seeds/001_policy_baseline.sql` (`pol_version`) и опциональные сиды внутри модулей (`extensions/*/seed.sql`) применяются идемпотентно через `ops.seed`.
- **Гибридный IR и поиск (`012_ir_overlays_graph_search.sql`):** разреженные append-only уточнения в `lib_ir_overlay`, граф `lib_ir_node`/`lib_ir_edge`, ссылки на растры `lib_ir_raster_ref` (16-way hash по `snap`), сводки `lib_page_summary`, а также `PG_UNICODE_FAST`, `dict_int`, `fs.ru_tech`, UTS #39 `confusable_key`, `code_tokens` и `GIN fastupdate=off`.
- **Миграция `013_pol_calibration_cert.sql`:** `fs.pol_stratum_certificate` для сертификатов `Mondrian Cluster-LTT` (строгий `CHECK` минимального числа семейств, инвалидация и переходы дрейфа `e-CUSUM`).
- **Миграция `014_pol_derived_lineage.sql`:** `fs.pol_derived_artifact`, `fs.pol_derived_lineage` (W3C PROV-DM DAG), `FORCE RLS`, `fs.v_valid_artifacts` (`security_invoker = true`) и кэш `K_schema`.
- **Миграция `015_perf_indexes_and_lineage_guards.sql`:** 10 операционных/revocation-индексов, PG 19 `CYCLE`-проверки DAG, триггер кросс-тенантной целостности lineage и усиленная политика `FORCE RLS` `tenant_rev_isolation`.
- **Миграция `016_snapshot_lifecycle_gc.sql` (жизненный цикл слепков, GC и наблюдаемость):**
  - состояния `lib_snapshot.state`: `building | sealed | failed | superseded | quarantined | pruned`, поля `created_at`, `lifecycle_updated_at`, `superseded_by`, `pruned_at`, `pruned_reason`, `pin_reason`, `retention_policy` (дефолт `D13`: `'keep'`), `bytes_reclaimed`;
  - `fs.promote()` автоматически переводит заменённый `sealed`-слепок в `superseded` (`superseded_by`);
  - безопасная функция `fs.compact_superseded_snapshots(p_older_than interval DEFAULT interval '30 days', p_limit integer DEFAULT 100, p_dry_run boolean DEFAULT true)` под advisory-lock иерархией `011` (`ns=1` → `ns=3`): никогда не удаляет `lib_head`, `pin_reason`, теги `gold_verified`/`pin`, `human_verified`-оверлеи, открытые `pol_finding`, неподтверждённые доставки `fs.wrk_delivery` (`ack IS NULL`; в заметках T25 таблица упоминалась как `hst_delivery`), активные `wrk_job`/`wrk_run` и активные `rev_training_permission`. Сохраняет `manifest`, `inventory_proof`, мета-запись `state = 'pruned'` и строку в `lib_audit`;
  - вспомогательные функции `fs.pin_snapshot`, `fs.quarantine_snapshot`, `fs.set_snapshot_retention_policy` и view `fs.v_storage_bloat_summary` (`security_invoker = true`);
  - Rust-обёртка `crates/pg/src/storage/gc.rs` (`SnapshotGcPolicy`, `compact_superseded`, `bloat_summary`) и CLI-команды `unidock gc-snapshots [--dry-run | --apply] [--older-than-days N] [--limit N]` и `unidock storage-bloat`.
- **Внешнее TTL-хранилище диагностических прогонов и масштаб `100k+`:**
  - `ops/run_store.py` (`RunRetentionPolicy`, `DiagnosticRunStore`) — локальное хранилище `<root>/YYYY-MM-DD/<doc_id>/<run_id>/` вне PG19 (`clean` = компактный `summary.json`, `fail`/`gap`/`disputed` = полный пакет по TTL и до `gold_verified` / снятия `pin`, квота, защита от traversal/symlink, `ops.scratch.Scratch`);
  - `ops/run_compare.py` (`RunMetrics`, `RunRecord`, `compare_runs`, `select_best_run`) — сравнение прогонов и выбор лучшего со строгим приоритетом вектора вето (`wrong_address == 0` → `critical_mismatches` → `topology_diffs` → `missing_blocks` → `native_gaps`);
  - `ops/scale_telemetry.py` (`estimate_scale_projection`, `build_monthly_partition_plan`, CLI `python3 -B -m ops.scale_telemetry`) — точная `Decimal`-оценка роста `lib_block`, `wrk_job`, `wrk_attempt`, `wrk_delivery` на `100k`/`500k`/`1M` документов и dry-run план помесячного партиционирования для будущей миграции `017+`;
  - read-only секция `storage_telemetry` в `ops/doctor.py` и эндпоинт `/v1/control/storage` (`adapters/host/review/control_storage.py`, схема `control-storage/1` в `schemas/host/v1/control-api.json`).
- **Миграция `011_gate_advisory_pitr_rls.sql`:** 3-уровневые `pg_advisory_xact_lock*` (`ns=1→2→3→99`) вместо синглтона `lib_gate FOR SHARE/UPDATE`, таблица `pol_tenant_gate`, поля PITR-якоря (`incarnation_id`, `last_timeline_id`, `acl_epoch`), `FORCE RLS` и `security_invoker` views.
- **Forward-compatible JSON:** `crates/model/src/extensible.rs` (`ExtensibleObservation`, `ExtensibleMetadata`) сохраняет неизвестные будущие поля без `#[serde(flatten)]` на критичных путях и не ослабляя строгие схемы D18 v1.

### 5. Права, аудит и пересмотр (`lib_gate`, `lib_audit`, `rev_*`)

- **`lib_gate`:** синглтон-строка (`CHECK (singleton)`) с текущим `space` (UUID), монотонно растущей `epoch`, флагом готовности `ready`, `watermark` и `active_index`.
- **`lib_audit`:** журнал решений (`actor`, `action`, `object_id`, `decision`, `epoch`, `proof`).
- **Цепочка допуска к обучению (`006_rev.sql`):**
  - `rev_amendment` (исправление) и `rev_review_action` (append-only; `reporter ≠ reviewer` с уникальным индексом `one_decision`);
  - `rev_provenance` закрепляет `family` и `cohort IN ('synthetic', 'development', 'regression', 'evaluation', 'unknown')`;
  - `rev_training_permission` и `rev_training_revocation` разделяют проверку исправления и право использовать пример для обучения;
  - view `eligible_amendment` автоматически исключает любой пример при отзыве, просрочке, неверной когорте или **наличии любого другого файла той же `family` вне `synthetic`/`development`**.

## Структура адреса `address/1`

Каждое наблюдение адресуется неизменяемым JSON-объектом (`schemas/v1/address.json`):

```json
{
  "v": 1,
  "space": "01a2ac00-5c88-7055-8251-3cc7e8841053",
  "rev": "rev-id",
  "snap": "snap-id",
  "part": "ocr3",
  "ref": "ocr3-row42",
  "selector": { "kind": "record", "path": ["42"] }
}
```

Для ячеек таблиц `selector` имеет вид `{"cell": "B7"}`, для вложенных таблиц — `{"kind": "nested_table_cell", "path": [...]}`.

## Цепочка криптографических доказательств

```text
block_hash(n) = SHA-256([n, codec, SHA-256([snap, part, loc]), raw_size, raw_sha, packed_sha, bounds, SHA-256(addresses)])
part.proof    = SHA-256([loc, [block_hash_0, ..., block_hash_{k-1}], gap_reason])
End.proof     = SHA-256([part_proof_0, ..., part_proof_{m-1}])
```

Любое искажение тела блока, смещение порядка, потеря части или подмена причины пропуска ломает проверку `lib_snapshot.inventory_proof` до публикации `lib_head`.

## Ссылки

- См. [опись миграций](../../migrations/pg19/SHA256SUMS), [описание схем](../reference/schemas.md) и [реестр таблиц и крейтов](../reference/component-status.md).
- Формулы координат, уверенности, Conformal Risk Control и `set_IoU`: [Математика и инварианты](mathematics.md).
- Представление форматов, сегментация строк и рабочие циклы: [Хранение сложных структур](document-representation.md) · [Процессы и механики](runtime-mechanics.md) · [Контуры обучения](learning-pipeline.md).
