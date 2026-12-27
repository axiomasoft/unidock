# Универсальное ядро и подключаемые предметные модули (`D12`)

Архитектура `unidock` строго разделена на **два независимых слоя**: предметно-независимый синтез документа в БД и переносимые предметные модули анализа поверх БД.

## Зачем разделять слои

Когда предметная логика (например, поиск конкретных колонок сметы) попадает внутрь OCR или читателей, система теряет универсальность:

- любой новый тип документа требует переписывания ядра;
- невозможно переиспользовать анализатор в другом проекте без всего конвейера парсинга;
- дообучение весов смешивает «общее качество чтения букв/цифр» со спецификой конкретного домена.

```mermaid
flowchart TB
    subgraph Core["Ядро unidock (0 предметного хардкода)"]
        R["Читатели Office / XLSB / ODS / PDF / TXT / Архивы"]
        C["5-уровневый каскад OCR"]
        DB[("PostgreSQL 19\nПолные неизменяемые слепки")]
        R --> DB
        C --> DB
    end
    subgraph Ext["Подключаемые предметные модули (D12)"]
        M1["Модуль смет\n(собственная модель + склейка 500+ стр.)"]
        M2["Модуль ТЗ\n(оборудование и техпараметры)"]
        M3["Новые модули\n(договоры, акты, паспорта)"]
    end
    DB -->|"host.read / мост"| M1
    DB -->|"host.read / мост"| M2
    DB -->|"host.read / мост"| M3
    M1 --> A["Агент / Приложение хоста"]
    M2 --> A
    M3 --> A
```

## Свойства предметного модуля (`D12`)

Каждый модуль оформляется как самостоятельный переносимый пакет/крейт поверх `host.read` или стандартного моста БД:

1. **Работа с полным синтезированным документом в БД:** модуль готов к документам на **500+ страниц**, **перепутанным или разорванным страницам**, шапке таблицы, отделённой от тела на другом листе, и **нескольким сущностям в одном файле** (например, 3 сметы внутри одного PDF).
2. **Собственная дообучаемая модель:** веса предметного модуля хранятся и версионируются отдельно от общих OCR-весов ядра.
3. **Сужение допуска:** по `D12` расширение может только сузить права доступа; конфликт политики закрывает действие.
4. **Оркестрация агентом:** агент подключает нужные модули, донастраивает их под задачу и забирает структурированный результат с точными ссылками `address/1` на исходные наблюдения в БД.

### Реализованный контракт и автономные модули (`adapters/extensions/`, `extensions/`)

Внутри ядра (`adapters/extensions/`) хранится **только предметно-независимый контракт плагинов `DomainModule v2`** (`schemas/domain-module/v2/contract.json`):

- `base.py` — `NumericObservation` (1-в-1 с `fs.srch_observation_number`), `DomainBlock`, `DomainDocument`, `DomainModelArtifact`, `DomainEscalationRequest`, `DomainModuleDescriptor`, `DomainModule`, `DomainAnalysisResult`, `guard_domain_training_cohort`;
- `module_base.py` — `BaseDomainModule`, `ExecutionContext`, `TuneOptions`, `WorkContext`, `generate_seed_sql`, `verify_seed_sql` (минимальный boilerplate-SDK, проверка выходной схемы `DomainOrchestrator` и верификация `seed.sql`);
- `lexers.py`, `grounding.py`, `weights_store.py`, `linear_head.py`, `verification_base.py` — общие безрегулярные примитивы (`AhoCorasickMatcher` / `UnicodeTableDfa`, заземлённый верификатор, хранилище весов, ленивый усреднённый перцептрон `O(1)` и базовые проверки);

> [!IMPORTANT]
> **Правило изоляции когорт `guard_domain_training_cohort` (`adapters/extensions/base.py:18,333-344`):**
> в `train_examples` (и аргумент `examples` метода `tune(...)`) допускаются **только** когорты `train`, `synthetic`, `development` с непустым `family_id` (не `""` и не `"unknown"`). Передача примеров с `cohort="validation"` (а также `holdout`, `regression`, `unknown`) в `train_examples` завершается отказом fail-closed (`ValueError: domain_cohort_leak:<family>:<cohort>`). Примеры когорты `validation` передаются **строго в `val_examples`** только для валидации и калибровки.
- `structural.py` — чистые структурные и математические примитивы без словарей и регулярных выражений (`parse_decimal_exact`, `column_type_signature`, `signature_similarity`, `discover_arithmetic_triples`, `order_pages_structurally`);
- `provenance.py` — W3C PROV-DM DAG, точные пары `DecimalPair` (`prec=256`), `compute_dag_merkle_sha256` (побайтовый паритет с Rust `crates/core/src/extensions/gate/`);
- `coverage.py` — учёт покрытия `A ⊔ I ⊔ G = S` и сжатие интервалов `explicitly_ignored`;
- `schema_cache.py` — делексикализация и кэш индукции схем `K_schema` (`max_retries=0`, запись только после `Decimal`-проверки);
- `calibration.py` — `Cluster CRC` калибровка по `family_id`;
- `embeddings.py` — нейтральный `OnnxTextEncoder` (`128-d`, честная телеметрия бэкенда) и `cosine_similarity` (без межмодульных импортов);
- `registry.py` — `DomainOrchestrator`.

Четыре барьера `narrowing_only` реализованы в `crates/core/src/extensions/` (Ed25519 Biscuit attenuation + `final_seal`, Proof & Coverage Gate, `K_schema` cache, изолированный runner) и миграциях `014_pol_derived_lineage.sql` / `015_perf_indexes_and_lineage_guards.sql` (`FORCE RLS`, `CYCLE`-проверки DAG, триггер кросс-тенантной целостности). Запрет скрытых регулярных выражений в `extensions/` и `adapters/extensions/` обеспечивается тройным барьером: Ruff `TID251` (`extensions/ruff.toml`), AST-тест и `sys.addaudithook` в `tests/unit/test_package_boundary.py`.

Сами предметные модули вынесены **за пределы ядра** в отдельный корневой каталог `extensions/` (импорт `extensions` из ядра и межмодульные импорты между разными `extensions/<name>/` запрещены; **все 3 модуля наследуют `BaseDomainModule`** и имеют честную телеметрию бэкенда `OnnxTextEncoder`, `LightGbmColumnClassifier` и GLiNER):

- **Модуль смет (`extensions/estimates/`):** на верхнем уровне стандартный контракт `D12` (`README.md`, `__init__.py`, `schema.json`, `model.json` `2.2.0`, `seed.sql`); реализация в 5 подпакетах: `engine/` (`extractor.py`, `stitcher.py`, `stitch_crf.py`, `tablevision_gate.py`, `ocr_projection.py`, `header_tree.py`, `ml_stack.py`, `v2_envelope.py`, `columns.py`, `classify.py`, `records.py`), `normalization/`, `parsers/` + `xsd/` (ГГЭ XML `3.01`/`4.01`/`4.02`/`.mge`, ФНС КС-2/КС-3 `1.00`, УПД `5.03`, `GSFX`, `АРПС 1.10`, `IFC 4.3`), `verification/` (4-уровневый `Decimal`-верификатор) и `training/`.
- **Модуль технических заданий (`extensions/tz/`):** `README.md`, `__init__.py`, `schema.json`, `model.json`, `seed.sql` + декларативные `lexicon.json`/`lexer_fsm.json`; реализация в `engine/` (`extractor.py`, `parameters.py`, `aho_dfa.py` Aho-Corasick + Unicode-DFA, `gliner_grounded.py` GLiNER2 + fail-closed `GroundedVerifier` + ГОСТ-штампы).
- **Композитный модуль сверки закупок (`extensions/procurement_reconcile/`):** 2-стадийное сопоставление (`VOR`/`LSR`/`TZ`/`KS2`/`KS3`/`KP`) на нейтральном `adapters.extensions.embeddings` с точным `Decimal(prec=256)` и транзитивным происхождением `PROV-DM`.

Оценка точности модулей поверх БД вынесена в `tools/eval/domain_eval.py`.

## Полные эталонные слепки (`reference-snapshot/1`)

Схема закреплена в [schemas/eval/v1/reference-snapshot.json](../../schemas/eval/v1/reference-snapshot.json), хранение архива вне Git с `SHA256SUMS` и контролем разделения семейств `train`/`validation`/`holdout` (D15) реализовано в `tools/eval/snapshots.py`.

### Конвейер создания эталона (`silver → gold`, `tools/eval/silver_to_gold.py`)

1. **Цифровые форматы (XLSX, DOCX, GSFX, born-digital PDF):** детерминированный код даёт точный базовый слой; визуальная проверка контролирует макет, скрытые слои и штампы.
2. **Сканы и сложные PDF:** сильная визуальная модель (уровня Neon через `AgyNeonDraftProvider` на 300–400 DPI PNG) строит полный черновик эталона (`silver`) с ролями блоков:
   `header`, `title`, `paragraph`, `table`, `cell`, `footnote`, `stamp`, `signature`, `sidebar`, `drawing_callout`, `unreadable`.
3. **Независимая проверка до `gold_verified`:**
   - `Decimal`-критик (`audit_table_decimals`) ловит арифметические ошибки внутри самого черновика;
   - пиксельно-геометрическая сверка (`audit_geometry` на базе `set_iou`/`io_new` из `adapters/common/alignment.py`) выявляет забытые участки с чернилами (боковики, штампы, мелкие сноски);
   - спорный остаток проходит арбитраж второй моделью или человеком; статус `gold_verified` присваивается только при нуле нерешённых расхождений;
   - усиленный протокол `silver → gold` включает **`Pure Double-Blind Gold Core (25–30%, ≥ 60 семейств)`**, запрет кросс-семейной утечки `silver` и **`5–10%` приманок** (`min_decoy_catch_rate ≥ 0.95`).

## Двухуровневый компаратор (`tools/eval/comparator.py`)

Если система извлекла боковой штамп до шапки (или после неё) — это **не ошибка**. Оценивать полный слепок нужно двумя уровнями:

| Уровень | Механизм | Стоимость | Что проверяет |
|---|---|---|---|
| **Уровень 1 (код)** | 5-компонентный вектор вето, DAG порядка чтения (`comparator_checks.py`), геометрическое сопоставление (`box_iou`, `IoNew`, `set_IoU`) и структурный diff таблиц | 0 токенов, детерминированно | Покрытие всех областей, значения `critical`-полей (цифры, знаки, единицы, даты, оговорки), слияния `rowspan`/`colspan` |
| **Уровень 2 (агент-арбитр)** | Точечный вызов с **`swap-A/B`** анти-позиционным арбитражем только на остаточную серую зону | Минимум токенов | Разделяет `layout_equivalent` и `semantic_loss` |

Качество самого компаратора проверяется на 50-парном эталоне `comparator_meta_eval_v1` (`tools/eval/comparator_meta.py`: `max_fnr_crit = 0.0`, `min_pc = 0.95`, `min_calm_rr = 0.95`, `min_alpha_gray = 0.85`).

## Раздельная оценка и хранение

- Архив эталонов хранится **вне Git** рядом с `corpus/archive`, с собственной описью `SHA256SUMS` и жёстким разделением семейств (`family_id`) на `train` / `validation` / `holdout (D15)`.
- Отдельно измеряются:
  1. **Полнота универсального синтеза** ядра `unidock` в БД против `reference-snapshot/1`;
  2. **Точность каждого предметного модуля** `D12` поверх уже синтезированных данных в БД.
