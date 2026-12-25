# Доменные префиксы таблиц PostgreSQL 19

## Цель

Пересобрать pre-alpha миграции `migrations/pg19/` с нуля по доменам с явными префиксами таблиц по аналогии с Agelto (`prc_*`, `ref_*`, `org_*`, `llm_*`, `ops_*`) и убрать номер этапа из имени `011_stage20_schema.sql`.

## Контекст

Сейчас все 57 таблиц схемы `fs` в `migrations/pg19/001..011` создаются без префиксов (`gate`, `blob`, `run`, `job`, `event`, `finding`, `amendment` и т.д.). Поскольку проект находится в ранней пред-альфе и боевых установок нет, чистая пересборка схемы предпочтительнее цепочки `ALTER TABLE RENAME`.

## Предлагаемая карта префиксов (57 таблиц)

| Префикс | Домен | Таблицы |
|---|---|---|
| `lib_` | Библиотека, оригиналы, слепки, ресурсы (19) | `gate` → `lib_gate`, `audit` → `lib_audit`, `blob` → `lib_blob`, `tenant_blob` → `lib_tenant_blob`, `replica` → `lib_replica`, `document` → `lib_document`, `revision` → `lib_revision`, `acquisition` → `lib_acquisition`, `tag` → `lib_tag`, `handler` → `lib_handler`, `snapshot` → `lib_snapshot`, `head` → `lib_head`, `part` → `lib_part`, `block` → `lib_block`, `anchor` → `lib_anchor`, `link` → `lib_link`, `migration_item` → `lib_migration_item`, `resource_pool` → `lib_resource_pool`, `allocation` → `lib_allocation` |
| `wrk_` | Выполнение, биллинг и доставка (17) | `run` → `wrk_run`, `request` → `wrk_request`, `job` → `wrk_job`, `input` → `wrk_input`, `dependency` → `wrk_dependency`, `wallet` → `wrk_wallet`, `attempt` → `wrk_attempt`, `observation` → `wrk_observation`, `ledger` → `wrk_ledger`, `outcome` → `wrk_outcome`, `candidate` → `wrk_candidate`, `evidence` → `wrk_evidence`, `verdict` → `wrk_verdict`, `subscriber` → `wrk_subscriber`, `event` → `wrk_event`, `delivery` → `wrk_delivery`, `ocr_staging` → `wrk_ocr_staging` |
| `pol_` | Политики, удержания, споры, расширения D12 (10) | `policy_version` → `pol_version`, `policy_history` → `pol_history`, `release_vote` → `pol_release_vote`, `original_hold` → `pol_original_hold`, `retirement` → `pol_retirement`, `finding` → `pol_finding`, `influence` → `pol_influence`, `affected_node` → `pol_affected_node`, `quality_change` → `pol_quality_change`, `extension_registration` → `pol_extension_registration` |
| `hst_` | Внешние ссылки хоста D18 (2) | `external_document` → `hst_external_document`, `external_version` → `hst_external_version` |
| `srch_` | Поиск и полный обход описи (10) | `generation` → `srch_generation`, `search_entry` → `srch_entry`, `search_entry_stage` → `srch_entry_stage`, `part_search_chunk` → `srch_part_chunk`, `observation_number` → `srch_observation_number`, `index_member` → `srch_index_member`, `search_cursor` → `srch_cursor`, `contribution` → `srch_contribution`, `scan` → `srch_scan`, `scan_item` → `srch_scan_item` |
| `rev_` | Исправления и допуски к обучению (6) | `amendment` → `rev_amendment`, `review_action` → `rev_review_action`, `reviewer` → `rev_reviewer`, `provenance` → `rev_provenance`, `training_permission` → `rev_training_permission`, `training_revocation` → `rev_training_revocation` |

*(Примечание: перед пересборкой перепроверить фактический список `CREATE TABLE` во всех файлах `migrations/pg19/*.sql` — в таблице выше сведены все текущие сущности, включая `lib_tenant_blob`, `wrk_ocr_staging` и секционированную `srch_entry_stage`.)*

## Целевая раскладка миграций

- `001_lib.sql` — домены, таблицы `lib_*` и базовые ограничения.
- `002_wrk.sql` — таблицы `wrk_*` и домен `units`.
- `003_pol.sql` — таблицы `pol_*` и триггеры политик.
- `004_hst.sql` — таблицы `hst_*`, view и функции D18 (`host_status`, `receive_bound`).
- `005_srch.sql` — таблицы `srch_*`, `norm_ru`, `trgm_key`, секционирование staging.
- `006_rev.sql` — таблицы `rev_*` и view `eligible_amendment`.
- `007_library_tx.sql`, `008_analysis_tx.sql`, `009_operations.sql`, `010_pending_read.sql` — транзакционные функции и служебные представления.
- Пересобрать `migrations/pg19/SHA256SUMS`.

## Чеклист

- [ ] Сверить полный перечень таблиц, view, триггеров и функций в `migrations/pg19/`.
- [ ] Пересобрать `migrations/pg19/` с доменными префиксами без номеров этапов в именах файлов и обновить `migrations/pg19/SHA256SUMS`.
- [ ] Обновить `migrations/install/permissions.sql`, `migrations/seeds/001_policy_baseline.sql` и `migrations/consumer/*.sql`.
- [ ] Обновить все SQL-запросы и ссылки в `crates/pg/`, `bins/fasynthes/`, `tests/` и `docs/internals/database-storage.md`.
- [ ] Проверить `tests/verify.sh`, `tests/verify-database.sh`, `tests/verify-integration.sh`, `tests/verify-search.sh` и `tests/verify-migration.sh`.
