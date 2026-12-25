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

- [ ] Добавить `schemas/domain-module/v2/contract.json` (`W3C PROV-DM DAG`, `discrepancy_class`, `coverage_accounting`) и обновить `schemas/SHA256SUMS`.
- [ ] Создать `migrations/pg19/014_pol_derived_lineage.sql` (`fs.pol_derived_lineage`, `v_valid_artifacts WITH (security_invoker = true)`) и обновить `migrations/pg19/SHA256SUMS`.
- [ ] Интегрировать `biscuit-auth v6.0.0`, `Proof & Coverage Gate`, кэш `K_schema` и изолированный раннер воркеров (`OCI`/`Landlock`/`WASI 0.3`).
- [ ] Включить `Ruff TID251` (enforced в CI), расширить `test_package_boundary.py` на `sre_compile`/`fnmatch`/`lark`/`spacy` и добавить динамический тест `sys.addaudithook`.
- [ ] Обновить `adapters/extensions/` под `DomainModule v2` и кластерный CRC.
- [ ] Перевести `extensions/estimates/` на дерево шапки + `USER2-small`/`rubert-tiny2` ONNX + `LightGBM` + `CRF` + кэшируемую LLM-индукцию (`|L| ≤ 18`, `max_retries=0`) + `coverage_accounting`.
- [ ] Перевести `extensions/tz/` на `daachorse` + Unicode-DFA + `GLiNER2` + `Grounded Verifier` + классификацию штампов ГОСТ.
- [ ] Создать `extensions/procurement_reconcile/` (2-стадийный матчинг + транзитивный `pol_derived_lineage`) и пройти adversarial-тесты изоляции.
