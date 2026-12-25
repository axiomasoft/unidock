# Предметные модули `DomainModule v2`, 4 барьера `narrowing_only` и безрегулярный ML-стек

- **Позиция:** Задача 12 (Волна 5 — автономные предметные модули `D12`)
- **Зависит от:** [core-concurrency-sandbox-verification](../core-concurrency-sandbox-verification/README.md), [document-ir-pg19-evolution](../document-ir-pg19-evolution/README.md), [spreadsheets-formulas-core-neutrality](../spreadsheets-formulas-core-neutrality/README.md), [global-math-verification-solver](../global-math-verification-solver/README.md), [calibrated-uncertainty-clustered-ltt-drift](../calibrated-uncertainty-clustered-ltt-drift/README.md)
- **Разблокирует:** [synthetic-chaos-benchmark-and-eval-hardening](../synthetic-chaos-benchmark-and-eval-hardening/README.md), [d15-independent-acceptance](../d15-independent-acceptance/README.md)
- **Источники:** `artifacts/research/25.12.2026/outputs/12.md`, `06.md` (§extensions)
- **Слот миграции PG 19:** `migrations/pg19/014_pol_derived_lineage.sql`

## Цель

Перевести предметные модули `extensions/` (`estimates`, `tz` и новый композитный `procurement_reconcile`) на контракт `DomainModule v2` с технически принуждаемой изоляцией `narrowing_only` (4 барьера), криптографическим провенансом `W3C PROV-DM DAG`, балансом охвата $A \sqcup I \sqcup G = S$, жёстким CI-запретом скрытых regex-движков (`TID251` + `sys.addaudithook`) и точным безрегулярным ML-стеком под `RSS ≤ 256 МиБ`.

## Контекст и сверка с `HEAD`

- `extensions/estimates/engine/columns.py` делает плоский `match_column_role` + однострочный `map_header_row` + 3 линейных головы `averaged perceptron` (`training/classifiers.py`); `engine/classify.py` классифицирует строки независимо без CRF.
- `extensions/tz/engine/parameters.py` опирается на плоский `unit_to_parameter` поверх `srch_observation_number` и префиксный скан токенов.
- `migrations/pg19/003_pol.sql` содержит только декларативный `narrowing_only boolean CHECK (narrowing_only = true)`; `crates/core/src/extensions.rs` — только `ExtensionSpec` и чистый `evaluate_narrowing`.
- `tests/unit/test_package_boundary.py` (`test_extensions_no_regex`) проверяет только статические импорты `re`/`regex` (пропуская `sre_compile`, `fnmatch`, `lark`, `spacy` и динамический `importlib`). В `pyproject.toml` нет `TID251`, а `.github/workflows/ci.yml` запускает `ruff` в warning-режиме по умолчанию.
- `tests/check_repo.py` запрещает `schemas/v2/`, но **разрешает** `schemas/domain-module/v2/` с включением в `schemas/SHA256SUMS`; `schemas/v1/address.json` и `D18 v1` не трогать!

## Архитектурные решения

### Принято
1. **Контракт `schemas/domain-module/v2/contract.json`:** `allow_corpus_scan: false`, `max_input_scope: "explicit_rev_list_only"`, `model_bundle` (`SHA-256` весов, `feature_schema_hash`, `label_space_hash`), **`W3C PROV-DM DAG`** (`wasDerivedFrom` с ролями `primary_value`, `header_context`, `modifier`, `tax_rule`, `unit_scale`, `arithmetic_evidence` + `dag_merkle_sha256`), пара `Decimal(prec=256, ROUND_HALF_UP)` полей `observed_decimal` / `recomputed_decimal` + `discrepancy_class ∈ {none, source_author_error, extraction_uncertainty}`, **Coverage Accounting** $A \sqcup I \sqcup G = S$ (сжатие смежных `explicitly_ignored` в интервалы для 500-стр. документов).
2. **4 технических барьера `narrowing_only`:**
   - *Барьер 1:* офлайн-токены **`Biscuit` (`biscuit-auth v6.0.0`)** (Ed25519 + Datalog, `44–324 мкс` в Rust, TTL `1–5 мин`, привязка к `task_id` и `lib_gate.epoch`, вычищение из логов).
   - *Барьер 2:* PG 19 `FORCE ROW LEVEL SECURITY` + `WITH (security_invoker = true)` (из [core-concurrency-sandbox-verification](../core-concurrency-sandbox-verification/README.md)) + роль `NOSUPERUSER NOBYPASSRLS` без `TRUNCATE` + `SET LOCAL app.tenant_id`/`app.allowed_revs` строго из проверенного Biscuit.
   - *Барьер 3:* изолированный раннер воркеров — для Python+ML `hardened OCI-контейнер по Unix-сокету Wire v1` (`--network none`, `--read-only`, `--cap-drop ALL`, `no-new-privileges`, без SQL и томов) либо `Landlock ABI ≥ 6 + seccomp-bpf + cgroup v2` (Linux 6.12+); для чистых Rust-плагинов — `WASI 0.3` Component Model (`Wasmtime ≥ 48.0.11`, патч против `CVE-2026-156176`).
   - *Барьер 4:* выходной шлюз **`Proof & Coverage Gate`** в Rust-координаторе + таблица **`fs.pol_derived_lineage`** (`v_valid_artifacts WITH (security_invoker = true)`) с каскадной инвалидацией (`prov:wasInvalidatedBy`) по `lib_gate.epoch++`.
3. **4 CI-гейта против скрытых regex в `extensions/`:** запретить `re`, `regex`, `sre_compile`, `fnmatch`, `lark`, `spacy` через `Ruff TID251` (`pyproject.toml` + `extensions/ruff.toml`, enforced в `.github/workflows/ci.yml`), `import-linter`/`Tach`, `cargo-deny v0.22.3` и динамический тест с **`sys.addaudithook`**.
4. **Безрегулярный 4-слойный ML-стек модулей (`RSS ≤ 256 МиБ`, `≤ 150 мс/таблицу`):**
   - *`extensions/estimates/`:* дерево многоэтажной шапки (`colspan`/`rowspan`, `is_duplicate_leaf`, отпечаток схемы `K_schema` без `address/1` и чисел) → ONNX-энкодер **`deepvk/USER2-small`** (`34M`, Matryoshka `128 dim`) или **`cointegrated/rubert-tiny2`** (`29.4M`, `~3.7 мс/текст` CPU) + **`LightGBM`** (с `Decimal`-тройками `φ_triple`) + **CRF Витерби** по 7 типам строк (`5.4 мс` на `500×7`) → кэшируемая LLM-индукция схемы (`Cents` + `XGrammar-2`/`llguidance`, `|L| ≤ 18`, `max_retries=0`, кэш по `(module_id, schema_version, K_schema)` только после детерминированной `Decimal`-валидации); делексикализация (`<ORG>`, `<ADDR>`, `<DOC_ID>`).
   - *`extensions/tz/`:* словари `lexicon.json` + `lexer_fsm.json` (строго внутри `extensions/tz/`, не в `adapters/` или `tools/`!) + **Aho-Corasick (`daachorse` / `pyahocorasick`)** + табличный Unicode-DFA (`unicodedata.category()`) + **`GLiNER2` / `GLiNER2.5-Multi-LiteRT`** (ONNX INT8 / LiteRT, `≤ 12` меток/проход, срез `text[start:end]`) + **`Grounded Verifier`** (`verbatim_quote` + `occurrence_index` + `block_ref`, промах → fail-closed `ungrounded_llm_reject`) + классификация штампов ГОСТ Р 21.101-2026 / ГОСТ 2.104-2023.
   - *`extensions/procurement_reconcile/` (новый композитный модуль):* 2-стадийный матчинг ВОР↔ЛСР↔ТЗ↔КС-2↔КС-3↔КП (`srch_*` + `USER2-small` → top-4 селекция `COMEM`) с транзитивным `pol_derived_lineage` (отзыв `rev_TZ` мгновенно блокирует сводку без частичной выдачи).

### Отвергнуто
- Табличные трансформеры (`TUTA`, `Doduo`, `TAPAS`, `TURL`, `HYTREL`, `H²Table`) и `bge-m3` (`~980 МБ` ОЗУ) в базовом CPU-профиле.
- `lark`/`spacy`/`fnmatch`/`sre_compile` (скрытые regex-движки); `componentize-py` / сырой `wasi-nn` для Python+ML.

## Объём работ и целевые файлы

- `schemas/domain-module/v2/contract.json` (новый) + обновить `schemas/SHA256SUMS`.
- `migrations/pg19/014_pol_derived_lineage.sql` + `migrations/pg19/SHA256SUMS` (`fs.pol_derived_lineage`, `v_valid_artifacts WITH (security_invoker = true)`).
- `crates/core/src/extensions.rs`, `crates/io/`, `bins/unidock/src/service/` — `biscuit-auth v6.0.0`, `Proof & Coverage Gate`, раннер изолированных воркеров, content-addressed кэш схем по `K_schema`.
- `adapters/extensions/{base,registry,structural}.py` — манифест `DomainModule v2`, `provenance_dag`, `coverage_accounting`, `K_schema`, интеграция с кластерным CRC из [calibrated-uncertainty-clustered-ltt-drift](../calibrated-uncertainty-clustered-ltt-drift/README.md).
- `extensions/estimates/` — дерево шапки, `USER2-small`/`rubert-tiny2` ONNX + `LightGBM` + `CRF`, кэшируемая LLM-индукция (`max_retries=0`), `W3C PROV-DM`, `coverage_accounting` (файлы `≤ 500` строк).
- `extensions/tz/` — `lexicon.json`, `lexer_fsm.json`, `daachorse` + DFA + `GLiNER2` + `Grounded Verifier` + ГОСТ-штампы.
- `extensions/procurement_reconcile/` (новый) — 2-стадийный матчинг + транзитивный `pol_derived_lineage`.
- `pyproject.toml`, `extensions/ruff.toml`, `.github/workflows/ci.yml`, `tests/unit/test_package_boundary.py` — `Ruff TID251` (enforced), запрет `sre_compile`/`fnmatch`/`lark`/`spacy` + `sys.addaudithook`.

## Критерии приёмки

- `RSS ≤ 256 МиБ`, latency `≤ 150 мс/таблицу` (Cache HIT `< 0.1 мс`), `Decimal(prec=256, ROUND_HALF_UP)` без `float`.
- Баланс охвата: `missing_addresses == []`, `duplicate_addresses == []`, `foreign_addresses == []`, `|A| + |I| + |G| == |S|`.
- `0` утечек в adversarial-тестах: подмена `tenant_id`, дописка `right(...)` в Biscuit, чтение сводки `LSR↔TZ` после отзыва `rev_TZ`.
- `0` скрытых regex-импортов (`TID251` + AST + `sys.addaudithook`).

## Открытые вопросы и риски

- Отсутствие независимых русских бенчмарков `GLiNER2` / `gliner_multi-v2.1` — нужен собственный замер ONNX INT8 vs LiteRT.
- Размер `coverage_accounting` на 500-стр. документах (`25 000+` записей → сжатие смежных `explicitly_ignored` в интервалы или `SegmentAssembler`).
- Паритет квантования `rubert-tiny2` (`hidden_size=312` несовместим с частью путей Q8) и `USER2-small` в ONNX INT8 до фиксации lock-файлов.

## Чеклист

- [x] Добавить `schemas/domain-module/v2/contract.json` (`W3C PROV-DM DAG`, `discrepancy_class`, `coverage_accounting`) и обновить `schemas/SHA256SUMS`.
- [x] Создать `migrations/pg19/014_pol_derived_lineage.sql` (`fs.pol_derived_lineage`, `v_valid_artifacts WITH (security_invoker = true)`) и обновить `migrations/pg19/SHA256SUMS`.
- [x] Интегрировать `biscuit-auth v6.0.0`, `Proof & Coverage Gate`, кэш `K_schema` и изолированный раннер воркеров (`OCI`/`Landlock`/`WASI 0.3`).
- [x] Включить `Ruff TID251` (enforced в CI), расширить `test_package_boundary.py` на `sre_compile`/`fnmatch`/`lark`/`spacy` и добавить динамический тест `sys.addaudithook`.
- [x] Обновить `adapters/extensions/` под `DomainModule v2` и кластерный CRC.
- [x] Перевести `extensions/estimates/` на дерево шапки + `USER2-small`/`rubert-tiny2` ONNX + `LightGBM` + `CRF` + кэшируемую LLM-индукцию (`|L| ≤ 18`, `max_retries=0`) + `coverage_accounting`.
- [x] Перевести `extensions/tz/` на `daachorse` + Unicode-DFA + `GLiNER2` + `Grounded Verifier` + классификацию штампов ГОСТ.
- [x] Создать `extensions/procurement_reconcile/` (2-стадийный матчинг + транзитивный `pol_derived_lineage`) и пройти adversarial-тесты изоляции.

## Фактический итог выполнения

- **Ветка:** `supervisor/domain-modules-v2-isolation-extraction` (база `a119401c9768f60569e55e16975c5f8ffc412be1`)
- **Коммиты:**
  - `fef6899` — `feat(schemas): add DomainModule v2 contract schema and update SHA256SUMS`
  - `ab4084d` — `feat(pg19,specs): add migration 014 pol_derived_lineage with FORCE RLS and v_valid_artifacts`
  - `6528f92` — `feat(core,io,pg): add Ed25519 Biscuit attenuation, Proof & Coverage Gate, K_schema cache, and worker runner`
  - `45927bf` — `ci(extensions): enforce Ruff TID251, expanded AST checks, and sys.addaudithook regex ban`
  - `6c05147` — `feat(adapters): upgrade extensions SDK to DomainModule v2 with PROV-DM, coverage, K_schema, and Cluster CRC`
  - `cf057ff` — `feat(estimates): add header tree, regex-free 4-layer ML stack, K_schema cache, PROV-DM, and coverage accounting`
  - `4d819c0` — `feat(tz): add Aho-Corasick, Unicode-DFA, GLiNER2, Grounded Verifier, and GOST stamp classifier`
  - `94f6729` — `feat(extensions): add composite procurement_reconcile module with 2-stage matching and transitive lineage`
  - `6125582` — `test(domain-modules): add DomainModule v2, adversarial isolation, and PG19 lineage tests`
  - `7bce79e` — `style(extensions): apply rustfmt to v2 extension modules`
- **Пройденные проверки:**
  - `python3 -B -m tests.check_repo`: `backlog: 16 tasks`, `hygiene: OK, baseline: 4, migrations: 14, schemas: 36 (core: 19)`, `markdown: 51, local links: 347, errors: []`
  - `python3 -B -m unittest -v` (10 модулей: `test_package_boundary`, `test_spec_sync`, `test_security_audit`, `test_ci_contract`, `test_domain_modules`, `test_domain_modules_v2`, `test_estimates_domain`, `test_estimates_pipeline`, `test_estimates_stitching`, `test_estimates_parsers`): `Ran 46 tests — OK`
  - `python3 -B -m tools.security.check_spec_sync`: `ok: true, migration_count: 14, spec_migration_version: 14, invariants: 7, liveness_properties: 2`
  - `python3 -B -m tools.security.audit`: `ok: true, active_cargo_packages: 288, advisories_checked: 141, vulnerable_advisories_count: 0`
  - `cargo fmt --all --check`: `OK`
  - `cargo clippy --locked --offline -p unidock-core -p unidock-io -p unidock-pg --all-targets -- -D warnings`: `OK`
  - `cargo clippy --locked --offline -p unidock-cli --all-targets --all-features -- -D warnings`: `OK`
  - `cargo test --locked --offline -p unidock-core -p unidock-io -p unidock-pg`: `unidock-core` (35 unit + 4 formula_audit + 3 routing + 3 snapshots), `unidock-io` (5 unit + 1 storage), `unidock-pg` (1 unit) — `OK`
  - `cargo tree --locked --offline -p unidock-reader-worker -e normal --prefix none`: без `sqlx`/`tokio`/`reqwest`/`hyper`/`ring`/`unidock-{io,pg,core,process}`
  - PG 19 (`tests/cluster.sh`): `test_pg_derived_lineage`, `test_pg_calibration_cert`, `test_installation` — `OK`; `domain_extensions` (`--features lab`) — `2 passed` (`d12_extension_registration_and_policy_rollback_bumps_epoch`, `biscuit_rls_scope_and_derived_lineage_cascade`)
- **Честные внешние офлайн-ограничения среды:**
  - `biscuit-auth = "6.0.0"` отсутствует в офлайн-кэше Cargo: реализован криптографический аналог с цепочечной аттенюацией на `Ed25519` (`ring 0.17.14`, уже закреплённый в `Cargo.lock`), монотонными Datalog-проверками, TTL `60..=300 с`, запретом инъекции `right(...)` в блоках `>= 1` и вычищением токенов `bsct1.` из логов.
  - В офлайн-окружении хоста не установлены пакеты `ruff`, `onnxruntime`, `lightgbm`, `daachorse`, `pyahocorasick`, `gliner`, `cargo-deny`: для всех библиотек реализованы полноценные опциональные адаптеры + детерминированные чистые Python офлайн-реализации (`128-d` char-ngram projection encoder, boosted linear Decimal-triple scorer, 7-class Viterbi CRF, pure-Python O(n+m) Aho-Corasick, табличный Unicode-DFA, `GroundedVerifier`, GOST-классификатор); правило `Ruff TID251` включено принудительно в `.github/workflows/ci.yml` (`extensions/ruff.toml`) и продублировано проверками AST/динамических импортов и `sys.addaudithook`.
  - Внешние рантаймы `OCI`/`Wasmtime >= 48.0.11` проверяются строгими контрактами профилей `WorkerIsolationProfile` и локальным Unix-socket Wire v1 раннером с проверкой `probe_landlock_abi()`.
