# Потоковые читатели XLSX/ODS/XLSB, аудит формул и очистка ядра от доменных утечек

- **Позиция:** Задача 4 (Волна 2 — табличные форматы, формулы и нейтральность ядра)
- **Зависит от:** [core-concurrency-sandbox-verification](../core-concurrency-sandbox-verification/README.md), [document-ir-pg19-evolution](../document-ir-pg19-evolution/README.md)
- **Разблокирует:** [domain-modules-v2-isolation-extraction](../domain-modules-v2-isolation-extraction/README.md), [synthetic-chaos-benchmark-and-eval-hardening](../synthetic-chaos-benchmark-and-eval-hardening/README.md)
- **Источники:** `artifacts/research/25.12.2026/outputs/06.md`, `02.md`/`03.md` (утечки `UNIT`)

## Цель

Устранить фактические нарушения нейтральности ядра (L0 #1) на `HEAD`, закрыть пробелы форматов `XLSB` и `ODS` потоковыми Rust-читателями без `f64`, дооснастить `XLSX`/`XLSM`, внедрить 2-уровневый аудитор формул на `Decimal` и перенести версионированные сметные парсеры (ГГЭ XML, ФНС КС-2/КС-3, `GSFX`, `АРПС 1.10`) строго в `extensions/estimates/`.

## Контекст и сверка с `HEAD`

- **Подтверждённые доменные утечки в ядре (L0 #1):**
  - `crates/readers/src/office/ods.rs` содержит `detect_gge_profile` и отдаёт заглушку `ods_structure_only`.
  - `crates/readers/src/office/gsfx.rs` держит сметный парсер внутри ядра Rust вместо `extensions/estimates/`.
  - `adapters/ocr/layout/ruled.py` (`UNIT`) и `adapters/ocr/pipeline/document.py` (`_DEFAULT_UNIT_RE`) содержат русские единицы измерения по умолчанию.
- **Контракт `schemas/v1/cell.json`:** имеет `additionalProperties: false` и `style: integer|null` — ломать v1 нельзя; новые метаданные (`spill_anchor`, `macro_present_unexecuted`, `numeric_source="binary_f64"`) писать через оверлеи (`lib_ir_overlay`) или новую версионированную схему с обновлением `schemas/SHA256SUMS`.
- **Вычислительная точность:** в ядре запрещён `float` для денег/объёмов/итогов — строгий `Decimal(prec=256, ROUND_HALF_UP)` и различение `0`, `""`, `absent`, `gap`.

## Архитектурные решения

### Принято (Вариант D — гибридный потоковый стек)
1. **Полная очистка ядра:** в `crates/readers/` остаются только нейтральные потоковые `ZIP`, `XML` (без `DOCTYPE`/XXE/сети) и `TXT` (`UTF-8`, `UTF-16`, `CP1251`, `CP866`, `KOI8-R`). Удалить `detect_gge_profile` из `ods.rs`, перенести семантику `gsfx.rs` в `extensions/estimates/`, убрать русские `UNIT`/`_DEFAULT_UNIT_RE` из `adapters/ocr/` (единицы передаются снаружи из `extensions/`).
2. **Дооснащение потокового Rust `XLSX`/`XLSM` (`quick-xml` + `SstArena`):** добавить `xl/metadata.xml` (`XLDAPR` и `cm` → `spill_anchor`), `xl/externalLinks/*`, `xl/comments*.xml` / `xl/threadedComments/*`, `xl/pivotCache/*`, текстовые подписи `xl/charts/*`, флаг `xl/vbaProject.bin` (`macro_present_unexecuted`, никогда не исполнять!), `HashMap<u32, SharedFormulaMeta>` (`≤ 65 536` записей вместо разреженного `Vec` по `si`) и zero-unsafe ABNF-парсер `numFmt` по `[MS-OE376] §3.8.30`.
3. **Нативный потоковый Rust `ODS` (`ODF 1.2–1.4`, `quick-xml`):** заменить `ods_structure_only`; читать сырой `office:value` (минуя `f64`), `number:display-factor` (`§19.346`), RLE-обработку `table:number-rows-repeated` / `table:number-columns-repeated` (защита от `repeated`-бомб) и активную карту `<table:covered-table-cell>`.
4. **Нативный потоковый Rust `XLSB` (`BIFF12`, `[MS-XLSB]` поверх `SstArena`):** префлайт `RecordSize ≤ 16 МиБ` (4-байтный varint допускает до 256 МиБ), `RkNumber` (`fInt=1`, `fX100=1`) напрямую в `Decimal` минуя `f64` (для `BrtCellReal`/`BrtFmlaNum` — тег `numeric_source="binary_f64"`), `BrtBundleSh.hsState` (`visible`/`hidden`/`veryHidden`), `BrtRowHdr`, `BrtExternSheet`, безопасная регистрация `BrtBigName` (`§2.4.309`, код `625`) без загрузки payload. *Допустимый тактический мост на 1 спринт для 8-семейной страты:* `calamine 0.40.0` с префлайтом ZIP-частей `≤ 16 МиБ` и обязательным `gap = xlsb_no_row_visibility_calamine`.
5. **2-уровневый аудитор формул (строго вне транзакций БД):**
   - *Уровень 1 (основной, Rust `Decimal`, `prec=256`, `ROUND_HALF_UP`):* `formualizer-parse 4.4.1/4.5.0` (MIT/Apache-2.0, Excel + OpenFormula AST) + DAG-детекция циклов (Кан/Тарьян); ядро функций (`+ - * / ^`, `SUM`, `SUMIF`, `SUMIFS`, `PRODUCT`, `ROUND`, `ROUNDUP`/`ROUNDDOWN` к 0, `INT`, `TRUNC`, `ABS`, `IF`, `IFERROR`, `IFS`, `AND`, `OR`, `MIN`, `MAX`, `AVERAGE`, `COUNT`/`COUNTA`, `VLOOKUP`, `INDEX`+`MATCH`, `SUBTOTAL 1..11/101..111` с реальным учётом `visibility.row` и пропуском вложенных `SUBTOTAL`).
   - *Уровень 2 (опциональный теневой оракул):* `Formualizer 0.18.0` (MIT/Apache-2.0, 400+ функций, `XLDAPR`/`A1#`, `--external-links refuse|cached`, фикс. `clock`/`seed`, лимиты `maxInputBytes`/`maxPartBytes`/`maxAffectedWork`/`budget_ms`) за трейтом `ShadowFormulaOracle`, только на неподдерживаемых функциях Excel 365 (`XLOOKUP`, `FILTER`, `SORT`, `LET`, `LAMBDA`, `NPV`, `IRR`), все результаты помечаются `ieee754_only`.
6. **Версионированные отраслевые парсеры строго в `extensions/estimates/`** (+ офлайн-реестр XSD с `SHA256SUMS`): **ГГЭ XML** (федеральные `3.01` для ЛСР РИМ/БИМ, ОС, ССР, Сводки затрат, ВОР; КА `4.02`; ПЗ `4.01`; региональные `.mge` `1.09.13` — **федеральной `3.02` нет, XSD для СВОР отсутствует!**), **ФНС КС-2/КС-3 `1.00`** (Приказ № ЕД-7-26/691@; УПД `5.03`), **`GSFX`** (`Data.xml` + `Properties.txt`; зашифрованные → `gap = gsfx_encrypted_container`), **`АРПС 1.10`** (`CP866`/`CP1251`, сигнатура `1#АРПС 1.10#`, пустое поле → `absent` + `arps_empty_coerced_zero`).
7. **Опциональный контур `IFC 4.3` (`ISO 16739-1:2024`) / `Qto_*` вне ядра:** `ifc-lite-core` (`MPL-2.0`) или отдельный процессный адаптер `IfcOpenShell >= 0.8.5` (`LGPL-3.0`) с дедупликацией составных стен (`IfcWall` + `IfcCovering`).

### Отвергнуто
- **`LibreOffice --headless` в рантайме (категорический запрет):** критические RCE (`CVE-2026-104692/104007/104815/8357/8358/6040`), несовместим с `seccomp` и `RSS ≤ 256 МиБ` (допустим только в офлайн-CI для генерации фикстур).
- **`oxml` (Rust):** `RUSTSEC-2026-0672` (DTD DoS).
- **`calamine 0.40.0` как основной ридер XLSX/ODS:** `Data::Float(f64)`, закрытый API скрытых строк `#237`, непотоковый SST в RAM.
- **`umya-spreadsheet` / `spreadsheet-ods`:** полный DOM в RAM (`f64`), риск OOM на `repeated`-бомбах.
- **`IronCalc 0.9.1`:** пре-1.0, `f64`, нет внешних ссылок/3D, `1 703 мс` на 1 000 `VLOOKUP`.
- **Python-стек (`openpyxl`, `formulas`, `xlcalculator`, `pyxlsb`, `odfpy`):** `float`, медленнее в `9–804×`, copyleft-конфликты (`EUPL-1.2`/`LGPLv3+`), OOM.

## Объём работ и целевые файлы

- `crates/readers/src/office/ods.rs` — удалить `detect_gge_profile`; реализовать потоковый `quick-xml` парсер ODF 1.2–1.4 с RLE-контролем и `number:display-factor`.
- `crates/readers/src/office/gsfx.rs` — убрать сметный парсер из ядра, оставить нейтральную потоковую распаковку ZIP+XML.
- `crates/readers/src/office/xlsb.rs` (новый) — потоковый `BIFF12` поверх `SstArena` (с префлайтом `RecordSize ≤ 16 МиБ`).
- `crates/readers/src/xlsx/` — `metadata.xml`, `externalLinks`, `comments`/`threadedComments`, `pivotCache`, `charts`, `vbaProject.bin`, `HashMap` shared formulas, ABNF `numFmt`.
- `crates/formula-audit/` (или `crates/core/src/formula_audit/`) — Уровень 1 (`formualizer-parse` + `Decimal(prec=256)`) + опциональный `ShadowFormulaOracle` (`Formualizer 0.18.0`).
- `adapters/ocr/layout/ruled.py` и `adapters/ocr/pipeline/document.py` — убрать зашитые русские `UNIT` / `_DEFAULT_UNIT_RE`.
- `extensions/estimates/` — версионированные парсеры ГГЭ XML (`3.01`, КА `4.02`, ПЗ `4.01`, `.mge` `1.09.13`), ФНС КС-2/КС-3 `1.00`, `GSFX`, `АРПС 1.10`, офлайн-реестр XSD + `SHA256SUMS` (без `re`/`regex`!).
- `tests/` — фикстуры `XLSB`/`ODS`/`repeated`-бомб/расхождения кэша формулы/скрытых строк `SUBTOTAL 109` vs `9`.

## Критерии приёмки

- `python3 -B -m unittest tests.unit.test_package_boundary` проходит без единой доменной утечки в ядре (`crates/`, `bins/`, `adapters/`, `tools/`, `ops/`).
- Потоковый разбор `XLSX`/`XLSB`/`ODS` (включая `> 16 МиБ` SST и `repeated=1024+`) укладывается в `RSS ≤ 256 МиБ` без `f64` в `RkNumber`/`office:value`.
- `SUBTOTAL 109` vs `9` корректно учитывает `visibility.row`; устаревший кэш формулы явно детектируется без тихой подмены `0`/`""`/`absent`/`gap`.
- `schemas/v1/cell.json` (и `D18 v1`) не изменён.

## Открытые вопросы и риски

- Уточнение сроков перехода с временного моста `calamine` (если используется на 1 спринт) на нативный потоковый `xlsb.rs`.
- Покрытие региональных диалектов ГГЭ/МГЭ XML и отсутствие официального XSD для СВОР.
- Интеграция опционального `IfcOpenShell` строго вне базового контейнера `application`.

## Чеклист

- [x] Удалить `detect_gge_profile` из `crates/readers/src/office/ods.rs` и вынести сметный парсер из `crates/readers/src/office/gsfx.rs` в `extensions/estimates/`.
- [x] Убрать зашитые русские `UNIT` / `_DEFAULT_UNIT_RE` из `adapters/ocr/layout/ruled.py` и `adapters/ocr/pipeline/document.py` (передавать снаружи).
- [x] Дооснастить потоковый `crates/readers/src/xlsx/` (`metadata.xml`, `externalLinks`, `comments`, `pivotCache`, `charts`, `vbaProject.bin`, `HashMap` shared formulas, ABNF `numFmt`).
- [x] Реализовать нативный потоковый `crates/readers/src/office/ods.rs` (ODF 1.2–1.4, сырой `office:value`, RLE-защита, `<table:covered-table-cell>`).
- [x] Реализовать нативный потоковый `crates/readers/src/office/xlsb.rs` (`BIFF12` поверх `SstArena`, `RecordSize ≤ 16 МиБ`, `RkNumber → Decimal`, `hsState`, `BrtRowHdr`).
- [x] Реализовать 2-уровневый аудитор формул (`formualizer-parse` + `Decimal(prec=256)` + DAG циклов + `SUBTOTAL`, опциональный `Formualizer 0.18.0` за `ShadowFormulaOracle`).
- [x] Перенести/оформить в `extensions/estimates/` парсеры ГГЭ XML (`3.01`, КА `4.02`, ПЗ `4.01`, `.mge` `1.09.13`), ФНС КС-2/КС-3 `1.00`, `GSFX`, `АРПС 1.10` (без `re`) и офлайн-реестр XSD с `SHA256SUMS`.
- [x] Добавить тесты потоковых лимитов (`RSS ≤ 256 МиБ`), `SUBTOTAL 109`, RLE-бомб, расхождения кэша/формулы и `arps_empty_coerced_zero`.

## Фактический итог выполнения

- **Ветка:** `supervisor/spreadsheets-formulas-core-neutrality` (база `e3abf5528a6c42ebb26267752c67cc3acab0bc59`)
- **Атомарные коммиты:**
  - `a74a0c5` — `refactor(core): remove domain leaks from ods, gsfx, and ocr adapters` (удалены `detect_gge_profile`, доменный парсер `gsfx.rs`, русские `UNIT`/`_DEFAULT_UNIT_RE`; обновлён `engines/ocr/method.lock`; усилен `tests/unit/test_package_boundary.py`)
  - `ba4d3e1` — `feat(readers): harden streaming xlsx with metadata, supplementary parts, hashmap shared formulas, and abnf numfmt` (`numfmt.rs`, `metadata.rs`, `parts.rs`, `HashMap` shared formulas `≤ 65 536`, `spill_anchors` на уровне блока строки без поломки `schemas/v1/cell.json`, флаг `macro_present_unexecuted`)
  - `c131706` — `feat(readers): implement native streaming ods and biff12 xlsb readers` (нативные потоковые `ods.rs`, `xlsb_biff12.rs`, `xlsb.rs` поверх `SstArena`, интеграция в `unidock-reader-api`, `dispatch.rs`, `crates/pg/sql/storage.sql`, `tests/check-readers.sh`, тесты `crates/readers/tests/spreadsheet_streaming.rs`)
  - `fbd1035` — `feat(core): add two-tier decimal256 formula auditor and shadow oracle contract` (`crates/core/src/formula_audit/` — `decimal.rs`, `ast.rs`, `graph.rs`, `eval.rs`, `oracle.rs`, `mod.rs`, тесты `crates/core/tests/formula_audit.rs`)
  - `abb0f78` — `feat(estimates): add gge/mge xml, fns ks2/ks3, gsfx, arps 1.10 parsers and offline xsd registry` (`extensions/estimates/parsers/`, `extensions/estimates/xsd/` + `SHA256SUMS`, `tests/unit/test_estimates_parsers.py`; без `re`/`regex`)
  - `b73c723` — `style(rust): apply rustfmt and clippy cleanups`
- **Пройденные гейты:**
  - `python3 -B -m tests.check_repo` — OK (`backlog: 16 tasks`, `hygiene: OK`, `baseline: 4`, `migrations: 12`, `schemas: 29 (core: 19)`, `markdown: 50`, `local links: 339`, `errors: []`)
  - `python3 -B -m unittest tests.unit.test_package_boundary tests.unit.test_domain_modules tests.unit.test_estimates_domain tests.unit.test_estimates_parsers tests.unit.test_ocr_learning_and_doc tests.unit.test_xlsx_workbook` — OK (`40 tests`)
  - `cargo fmt --all --check` — OK
  - `cargo clippy --locked --offline -p unidock-reader-api -p unidock-core -p unidock-reader-worker --all-targets -- -D warnings` — OK
  - `cargo clippy --locked --offline -p unidock-readers --features office,pdf --all-targets -- -D warnings` — OK
  - `cargo test --locked --offline -p unidock-reader-api` — OK (`0 tests`)
  - `cargo test --locked --offline -p unidock-readers --features office,pdf` — OK (`34 lib` + `physical` + `spreadsheet_streaming` + `fuzz_surfaces` + `combat_limits` + `pdf_traps_acceptance`)
  - `cargo test --locked --offline -p unidock-readers --no-default-features --features xlsx --lib` — OK (`8 tests`)
  - `cargo test --locked --offline -p unidock-core` — OK (`30 lib` + `4 formula_audit` + `3 routing` + `3 snapshots`)
  - `cargo test --locked --offline -p unidock-reader-worker` — OK (`9 sandbox_audit` + `1 sandbox_sst`)
  - `cargo tree --locked --offline -p unidock-reader-worker -e normal --prefix none` — OK (запрещённых зависимостей `sqlx`/`tokio`/`reqwest`/`hyper`/`unidock-(io|pg|core|process)` нет)
  - `python3 -B ops/scratch.py status` — OK (только активный `fs-mb_yxieo` супервизора, `stale`/`unmanaged` нет)
- **Неизменяемые контракты:** `schemas/v1/cell.json`, `schemas/v1/address.json`, `schemas/host/v1/*`, `migrations/pg19/001..010` и `Cargo.lock` не изменены.
- **Честные внешние ограничения офлайн-хоста:**
  - Крейты `formualizer-parse 4.4.1/4.5.0` и `formualizer 0.18.0` отсутствуют в офлайн `Cargo.lock` и локальном кэше cargo registry; вместо правки `Cargo.lock` реализованы собственный чистый Rust-парсер AST (Excel + OpenFormula), точный `Decimal256` (`prec=256`, `ROUND_HALF_UP`), DAG циклов (Кан/Тарьян), ядро функций включая `SUBTOTAL 1..11/101..111` и полноценный контракт `ShadowFormulaOracle` с `OfflineFormualizerOracle` и безусловным тегированием `ieee754_only`.
  - Полные официальные дистрибутивы XSD Минстроя/ФНС являются внешними артефактами (федеральной схемы `3.02` и официальной XSD для СВОР не существует); в `extensions/estimates/xsd/` зафиксированы офлайн-контракты `3.01`/`4.02`/`4.01`/`1.09.13`/`1.00`/`5.03`, `registry.json` и `SHA256SUMS` с fail-closed проверкой целостности.
  - Внешний движок `IfcOpenShell >= 0.8.5` / `ifc-lite-core` не установлен на офлайн-хосте; реализован офлайн-контракт `extensions/estimates/parsers/ifc_contract.py` с дедупликацией составных стен (`IfcWall` + `IfcCovering`) и честным статусом недоступности движка.
  - `artifacts/research/25.12.2026/outputs/06.md` отсутствует в данном worktree (работа выполнена по живому `HEAD`, `AGENTS.md` и контракту данной карточки).
