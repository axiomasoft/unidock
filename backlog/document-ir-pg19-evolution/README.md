# Эволюция Document IR, PostgreSQL 19 и снятие лимитов объёма

- **Позиция:** Задача 2 (Волна 1 — фундамент данных и масштабируемость)
- **Зависит от:** [core-concurrency-sandbox-verification](../core-concurrency-sandbox-verification/README.md)
- **Разблокирует:** [pdf-internals-gatekeeper-render-sandbox](../pdf-internals-gatekeeper-render-sandbox/README.md), [spreadsheets-formulas-core-neutrality](../spreadsheets-formulas-core-neutrality/README.md), [scan-geometry-reversible-pipeline](../scan-geometry-reversible-pipeline/README.md), [multipage-stitching-and-pss](../multipage-stitching-and-pss/README.md), [global-math-verification-solver](../global-math-verification-solver/README.md), [domain-modules-v2-isolation-extraction](../domain-modules-v2-isolation-extraction/README.md), [e14-physical-deletion-signoff](../e14-physical-deletion-signoff/README.md)
- **Источники:** `artifacts/research/25.12.2026/outputs/01.md`, `04.md` §4.6, `05.md`
- **Слот миграции PG 19:** `migrations/pg19/012_ir_overlays_graph_search.sql`

## Цель

Расширить схему PostgreSQL 19 многослойными append-only оверлеями и структурным графом `lib_ir_*` без поломки `address/1` и `inventory_proof`, вынести тяжёлые растры из TOAST в `lib_blob`, модернизировать русский/числовой гибридный поиск под PG 19.0 GA и снять жёсткие лимиты `1024` стр. / `4096` строк / `16 МиБ` PDF.

## Контекст и сверка с `HEAD`

- **Строгое соблюдение `AGENTS.md` L0 #2:** разрешены только 6 префиксов таблиц (`lib_`/`wrk_`/`pol_`/`hst_`/`srch_`/`rev_`). Предложенный в `01.md` 7-й префикс `ir_*` переименован в **`lib_ir_*`** (`lib_ir_node`, `lib_ir_edge`, `lib_ir_overlay`, `lib_ir_raster_ref`).
- **Реальные PK/FK живого DDL (`001_lib.sql`, `005_srch.sql`):**
  - `lib_snapshot` PK = `snap ident`; `lib_part` PK = `(snap, part)` (колонка причины `reason`); `lib_block` PK = `(snap, part, n)`, колонка тела = `body bytea` (`BlockCodec` в `crates/core/src/blocks.rs` пока содержит только `Json1`/`Zstd1`, хотя `CHECK` в SQL допускает `'png1'`).
  - `lib_link` имеет колонки `(src, a, dst, b, relation, method, certainty)` с `FK → lib_anchor(snap, ref)`.
  - `srch_generation` PK = `gen bigint`; `srch_entry` PK = `(gen, snap, ref, fragment)`; `srch_observation_number` PK = `(gen, snap, ref, fragment, ordinal)`. Существующий конфиг — `fs.ru_unaccent` (не `pg_catalog.russian`).
- **`#[serde(flatten)]` на `HEAD`:** присутствует в `crates/model/src/extensible.rs` (`ExtensibleObservation`, `ExtensibleMetadata`). Замороженные D18 `v1` контракты `flatten` не используют.
- **Жёсткие потолки на `HEAD`, блокирующие 500–2000 стр. и таблицы `20×50`:**
  - `1024` стр.: `crates/core/src/ocr_plan.rs`, `adapters/ocr/engines/local.py`, `crates/readers/src/office/pdf.rs` (`self.parts.len() < 1024`, `kids.len() <= 1024`, `self.bytes <= 4 << 20`), `schemas/ocr/v1/observation.json` (`page.maximum: 1024`).
  - `16 МиБ` PDF и `4096` записей: `adapters/ocr/engines/worker.py` (`LIMIT = 16 << 20`), `local.py` (`len(cells) <= 1500`, `len(rows) <= 4096`, frame `< 1 МиБ`), `observation.json` (`row.maximum: 4096`).
- **Контейнер PG 19 на `HEAD`:** `deploy/Dockerfile` использует `postgres:19.0-trixie`, но `deploy/start.sh` всё ещё запускает `initdb --encoding=UTF8 --locale=C` без тюнинга PG 19.0 GA.

## Архитектурные решения

### Принято
1. **Гибридная многослойность (Вариант C):** плотные первичные слои (`native_text`, `vector_lines`, `ocr_tesseract`, `ocr_paddle`) остаются запечатанными в `lib_block (zstd1, STORAGE EXTERNAL)`; разреженные уточнения (`vlm_local`, `vlm_external`, `decimal_critic`, `human_verified`) пишутся append-only в `lib_ir_overlay` на неизменяемый `address/1` без перезаписи `inventory_proof`. `lib_link` остаётся строго для геометрического перевыравнивания версий и межстраничных/структурных рёбер между якорями.
2. **Вынос бинарных растров и записей `> 1 МиБ` из TOAST:** все новые `png1` и сверхбольшие записи `> 1 МиБ` уходят в `lib_blob` + `lib_ir_raster_ref` (`affine_err_mpt <= 510`); в `lib_block` хранится только лёгкий inline-дескриптор `< 512 Б`. Новые `json1`-блоки запрещены при `raw_size > 2 000 Б` (оставить `json1` только на чтение архивов и inline `≤ 2 КБ`). Расчётная экономия: БД `-33..70%`, WAL `-30..66%`.
3. **Реляционный граф структуры и `PageStructuralSummary` (`early cutoff`):** `lib_ir_node` (разделы, поддокументы, таблицы, строки, сноски, штампы, спорные ячейки — **НЕ** отдельные слова) и `lib_ir_edge` (16 hash-партиций по `snap`, `no_self_loop`, связи `continues_vertical`, `continues_horizontal`, `contains_table`, `footnote_ref`, `modifies_scope`, `occludes`, `callout_targets`, `reads_before`, `caption_for`), плюс `lib_summary_blob` и `lib_page_summary` (`verified_epoch`, `changed_epoch`) для инкрементального `early cutoff`.
4. **Детерминированный резолвер активной проекции (`active-projection/1`):** ранги слоёв `human_verified=60` (`reporter ≠ reviewer`), `vlm_local/external=50`, `native_text` (чистый)=`40`, `ocr_paddle/tesseract=30`, `native_text` (`corrupted_cmap`/`stamp_occlusion`/скрытый)=`10`, `revoked/gap=0`. Победитель — `argmax(value_state != gap, R(layer), calibrated_conf_bps, overlay_id)` (`conf_bps ∈ [0..10000]` без `float`, тай-брейкер `UUIDv7`). `decimal_critic` никогда не подгоняет число; статусы: `RESOLVED`, `DISPUTED_ARITHMETIC`, `CONFIRMED_AUTHOR_ERROR`, `GAP`.
5. **Гибридный поиск PG 19:** для новых кластеров `initdb --encoding=UTF8 --locale-provider=builtin --builtin-locale=PG_UNICODE_FAST` (закрытие ловушки `pg_trgm` при `LC_CTYPE=C` в PG 18/19), расширение `dict_int` (`ABSVAL = true`), конфиг `fs.ru_tech` (копия `fs.ru_unaccent`), `srch_entry_tech_ext` (`confusable_key` по UTS #39 + `code_tokens text[]`, GIN `fastupdate=off`), `srch_number_si_ext` (`si_dimension`, `si_value`, `si_range_low/high`, `si_scale_factor`, `dim_tuple_si` — строго `NUMERIC`), RRF `k=60`. Опционально `pg_textsearch 1.6.1` (BM25, строго партиционированный по тенантам против утечки IDF при RLS) и `pgvector 0.8.7` (выключен по умолчанию).
6. **Канонизация схем и PG 19.0 GA тюнинг:** убрать `#[serde(flatten)]` (`schema_v: u16` + `ext: BTreeMap<String, Value>`), канонизация RFC 8785 (JCS) + UTF-8 NFC, `Decimal` только строкой; `io_method = worker`, `io_min_workers = 2`, `io_max_workers = 8` (не использовать удалённый `io_workers` и блокируемый `seccomp` `io_uring`), `jit = off`, `default_toast_compression = lz4`, `wal_compression = zstd`, `autovacuum_max_parallel_workers = 4`, удвоение `max_locks_per_transaction`, явный `STORED` на всех индексируемых generated-колонках, по-партиционный `REPACK (CONCURRENTLY)`.

### Отвергнуто
- **Parquet / Iceberg / Lance до `1.5–2 ТБ`:** `pg_lake`/`pg_duckdb` просаживают OLTP на `38–58%`; исключение — экспорт L4-выборок `> 1 млн` кропов.
- **Кодек `arrow1` в v1:** только если бенчмарк `B1` покажет `cold_read p95 > 500 мс` или десериализация JSON `> 30%`.
- **Protobuf / FlatBuffers / Cap'n Proto:** неканоничность SHA-256 или второй IDL.
- **`pg_largeobject`:** непартиционируемый глобальный каталог, утечки без `autovacuum`.
- **`pg_search` (ParadeDB, AGPL-3.0), `RUM`, `pgvectorscale`, `HypoPG`:** лицензия, отсутствие BM25/PG 19 или поддержки GIN/HNSW.
- **Отозванные из PG 19.0 GA фичи:** `SQL/PGQ`, `MERGE/SPLIT PARTITIONS`, `FOR PORTION OF`, онлайн-переключение checksums, `pg_get_*_ddl()`, `GROUP BY ALL`.

## Объём работ и целевые файлы

- `migrations/pg19/012_ir_overlays_graph_search.sql` + `migrations/pg19/SHA256SUMS`:
  - `lib_ir_node`, `lib_ir_edge` (`fillfactor=100`), `lib_ir_overlay` (`fillfactor=95`, строгие `CHECK` на 4 состояния и `author_error_flag`), `lib_ir_raster_ref` (`fillfactor=100`, `affine_err_mpt <= 510`) — 16 hash-партиций по `snap`.
  - `lib_summary_blob`, `lib_page_summary` (`verified_epoch`, `changed_epoch`) + покрывающие индексы на `lib_link(src, a, dst, b, relation, method, certainty)`.
  - `dict_int`, `fs.fs_intdict_abs`, `fs.ru_tech` (копия `fs.ru_unaccent`), `fs.srch_entry_tech_ext` и `fs.srch_number_si_ext` со стыковкой по реальным составным PK `(gen, snap, ref, fragment[, ordinal])`.
  - `ALTER TABLE fs.lib_block SET (fillfactor = 100, toast.autovacuum_vacuum_scale_factor = 0.02, toast.autovacuum_vacuum_cost_limit = 2000, autovacuum_parallel_workers = 2)`.
- `schemas/v1/active-projection.json` (новый) + расширение `schemas/ocr/v1/observation.json` (повысить лимиты страниц/строк без поломки D18 `v1`) + обновить `schemas/SHA256SUMS`.
- `crates/model/src/extensible.rs` — убрать `#[serde(flatten)]`, добавить `schema_v`, `ext: BTreeMap`, RFC 8785 JCS.
- `crates/core/src/{blocks,projection,ocr_plan}.rs`, `crates/readers/src/dispatch.rs`, `crates/readers/src/office/pdf.rs` — запрет новых `png1` и `json1 > 2 000 Б` в `lib_block`; вынос записей `> 1 МиБ` в `lib_blob`; правка `SegmentAssembler` на архивные 400-КБ сегменты (атомарный `pol_*` на уровне `anchor_ref`, разрез по пробелу в окне 380–400 КБ после NFC, проверка лимита после JSON-экранирования); резолвер `active-projection/1`; снятие жёстких потолков `1024` стр.
- `crates/core/` (поисковая проекция) — конечный автомат без `regex` для `confusable_key`, `code_tokens`, `si_numbers`.
- `crates/pg/src/` — запись/чтение `lib_ir_*`, `lib_summary_*`, `srch_*_ext`.
- `adapters/ocr/engines/{local,worker}.py` — снятие лимитов `1024` стр., `1500` ячеек, `4096` строк, `16 МиБ` PDF через потоковую/постраничную передачу.
- `deploy/start.sh` — `PG_UNICODE_FAST` для новых кластеров + параметры PG 19.0 GA.

## Критерии приёмки и бенчмарки `B1–B5`

- **`B1` (холодное чтение 500-стр. PDF, 600 блоков `zstd1`):** `p95 ≤ 350 мс` (SQL `≤ 200 мс` на NVMe); триггер `arrow1` → `p95 > 500 мс` или парсинг JSON `> 30%`.
- **`B2` (сборка 4 000 оверлеев 500-стр. PDF):** `p95 ≤ 10 мс` (на 10k `≤ 25 мс`), `0` нарушений `author_error_flag`.
- **`B3` (гибридный поиск `ФЕР-01-01-001-01` / `6ОО×400` / `1,0..1,5 м → 1200 мм`):** `p95 ≤ 80 мс`, `n_pending_pages = 0`, полнота `≥ 98%` на 100 контрольных запросах, рост времени индексации `≤ 1.5×`.
- **`B4` (64 потока `pgbench`, 60 с):** `MultiXactMember blks_read = 0`, `pg_stat_lock.fastpath_exceeded = 0`, `waits ≤ 1%`.
- **`B5` (TOAST и WAL):** доля `png1` в `lib_block` = `0%`; жёсткая блокировка при `> 15%` или WAL `> 1.4×` от IR.

## Открытые вопросы и риски

- Утечка IDF при RLS в `pg_textsearch 1.6.1` (только по тенант-партициям).
- Кросс-томная координация бэкапов, GC и DEK crypto-shredding между `lib_ir_raster_ref` и томом `originals`/`lib_blob`.
- Бессрочная поддержка архивных 400-КБ сегментов в `SegmentAssembler`.
- Плановый патч-апдейт PostgreSQL `19.0 → 19.1+` с проверкой `pg_amcheck`.

## Чеклист

- [x] Создать `migrations/pg19/012_ir_overlays_graph_search.sql` (`lib_ir_*`, `lib_summary_*`, `dict_int`, `fs.ru_tech`, `srch_*_ext`, тюнинг `lib_block`, индексы `lib_link`) и обновить `migrations/pg19/SHA256SUMS`.
- [x] Добавить `schemas/v1/active-projection.json`, поднять лимиты `schemas/ocr/v1/observation.json` (без поломки D18 `v1`) и обновить `schemas/SHA256SUMS`.
- [x] Удалить `#[serde(flatten)]` из `crates/model/src/extensible.rs`, внедрить `schema_v`, `ext: BTreeMap` и RFC 8785 JCS.
- [x] Вынести новые `png1` и записи `> 1 МиБ` из `lib_block` в `lib_blob` + `lib_ir_raster_ref`; запретить `json1 > 2 000 Б`; усилить `SegmentAssembler`.
- [x] Реализовать детерминированный резолвер `active-projection/1` в `crates/core/src/projection.rs` (ранги `60..0`, `conf_bps`, `UUIDv7`).
- [x] Реализовать конечный автомат поисковой проекции (`confusable_key`, `code_tokens`, СИ `NUMERIC`) без regex.
- [x] Обновить `crates/pg/src/` под `lib_ir_*`, `lib_summary_*`, `srch_*_ext` и PG 19 `ON CONFLICT DO SELECT` / `IGNORE NULLS` / `WITH RECURSIVE ... CYCLE`.
- [x] Снять жёсткие лимиты `1024` стр. / `1500` ячеек / `4096` строк / `16 МиБ` PDF в `ocr_plan.rs`, `pdf.rs`, `local.py`, `worker.py`.
- [x] Обновить `deploy/start.sh` (`PG_UNICODE_FAST` для новых кластеров и параметры PG 19.0 GA).
- [x] Прогнать и зафиксировать результаты бенчмарков `B1–B5`.

## Фактический итог выполнения

- **Миграция и схемы:** добавлена `migrations/pg19/012_ir_overlays_graph_search.sql` (16-партиционные `lib_ir_node`, `lib_ir_edge`, append-only `lib_ir_overlay` с триггером `protect()`, `lib_ir_raster_ref` с `affine_err_mpt <= 510`, `lib_summary_blob`, `lib_page_summary`, покрывающие индексы `lib_link`, `dict_int`/`fs.ru_tech`, `srch_entry_tech_ext` с `STORED`-колонками `trgm_norm` и `ts_ru_tech` + GIN `fastupdate=off`, `srch_number_si_ext`, `NOT VALID` ограничения на новые `png1` и `json1 > 2 000 Б` в `lib_block`, узкий `SECURITY DEFINER fs.register_raster_blob`); обновлены `migrations/pg19/SHA256SUMS`, `specs/core_safety.qnt`, `specs/itf/core_safety_traces.json`, `schemas/v1/active-projection.json`, `schemas/ocr/v1/observation.json`, `schemas/SHA256SUMS`.
- **Ядро и адаптеры:** удалён `#[serde(flatten)]` в `crates/model/src/extensible.rs` (`schema_v`, `ext: BTreeMap`, RFC 8785 JCS + UTF-8 NFC); реализованы `active-projection/1` (`crates/core/src/projection/active.rs`), конечный автомат `crates/core/src/search_tech.rs` (без regex и float), усиленный `SegmentAssembler` + NFC/пробельный разрез 380–400 КБ в `crates/readers/src/dispatch.rs`, PG19-адаптеры `crates/pg/src/storage/ir.rs` и индексный RRF `k=60` в `crates/pg/src/search/hybrid.rs`; сняты жёсткие лимиты страниц/строк/ячеек/PDF в `ocr_plan.rs`, `pdf.rs`, `text.rs`, `ocr.rs`, `adapters/ocr/engines/{local,worker}.py` (с обновлением `engines/ocr/method.lock`); обновлён `deploy/start.sh` (`PG_UNICODE_FAST` и параметры PG 19.0 GA).
- **Результаты бенчмарков `B1–B5` (PostgreSQL 19.0 GA, `--release`):**
  - **`B1`** (холодное чтение 600 блоков `zstd1`, 500-стр. PDF): `total p95 = 4.51 мс` (`<= 350 мс`), `SQL p95 = 0.45 мс` (`<= 200 мс`), `JSON p95 = 1.25 мс` (`27.7% <= 30%`, `arrow1` не требуется).
  - **`B2`** (сборка 4 000 / 10 000 оверлеев): сборка `4k p95 = 1.41 мс` (`e2e = 9.34 мс <= 10 мс`), сборка `10k p95 = 5.12 мс` (`<= 25 мс`), нарушений `author_error_flag = 0`.
  - **`B3`** (гибридный поиск `ФЕР-01-01-001-01` / `6ОО×400` / `1,0..1,5 м → 1200 мм`, 100 запросов): `p95 = 45.98 мс` (`<= 80 мс`), полнота `100.0%` (`>= 98%`), `fastupdate=off` на всех 3 GIN-индексах (`n_pending_pages = 0`).
  - **`B4`** (`pgbench` 64 клиента / 8 потоков, 60 с, `PG_UNICODE_FAST` + GUC PG 19.0 GA): `22 630 968` транзакций (`377 392.78 TPS`, средняя задержка `0.170 мс`, `0` ошибок), `MultiXactMember blks_read = 0`, `num_mxids = 0`, `pg_stat_lock.fastpath_exceeded = 0`, `waits = 0`.
  - **`B5`** (TOAST и WAL): доля `png1` в `lib_block = 0%` (`0/600`), сжатие `0.037` (`3 087 880 → 114 887 Б`), `WAL/IR = 0.355` (`<= 1.4×`).
- **Пройденные гейты:** `./tests/verify-database.sh`, `python3 -B -m tests.check_repo`, `tests.unit.{test_package_boundary,test_spec_sync,test_ocr_volume_limits,test_ocr_cascade,test_ocr_fields}` (35/35), `sha256sum -c schemas/SHA256SUMS`, `cargo fmt --all --check`, `cargo clippy --locked --offline -p unidock-{model,core,readers,pg,cli} --all-targets --all-features -- -D warnings`, `cargo test` по затронутым крейтам, `cargo tree -p unidock-reader-worker` (0 запрещённых зависимостей), интеграционные PG19-тесты (`contract`, `corpus`, `db_throughput`, `ir_evolution`, `restart`, `review`, `scan`, `search_ru_num`, `zstd_blocks`), `python3 -B ops/scratch.py status` (`clean`).
