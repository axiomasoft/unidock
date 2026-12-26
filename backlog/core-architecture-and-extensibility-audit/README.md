# Задача: Архитектурный аудит ядра, устранение костылей и реестровая расширяемость (`T21`)

[Бэклог](../README.md) · [Стандарт структуры](../../docs/architecture/repo-standard.md) · [Правила агента](../../AGENTS.md)

## Цель

Устранить накопленный за итерации 1–7 технический долг в `adapters/ocr/`, `benchmarks/` и `tools/`, синхронизировать Python ↔ Rust OCR-контракт и `engines/ocr/method.lock`, разорвать циклические зависимости и перевести конвейер распознавания на модульную реестровую архитектуру с декларативными политиками (`*Policy`) и типизированными контрактами верификации (`VerificationReceipt`, `ArbitratedReading`), чтобы добавление новых движков, фильтров, зондов и правил не превращалось в разрастание `if`-лестниц.

## Контекст (по результатам архитектурного аудита `Gemini Neon (XHigh)`, `HEAD cc761e3`)

Полный отчёт аудита сохранён в локальном артефакте `target/reports/architecture-audit-iter7.md`. Ключевые системные разломы на `HEAD`:

1. **Рассинхрон контракта Python ↔ Rust и пробелы в `method.lock`:**
   - `local.py:173` эмитит `kind="seal"`, `retry.py:137,250` пишет `readings["eslav"]` и `readings["cell_symbol"]`, `local_table.py:98` эмитит несколько `kind="table"` на страницу — при этом `bins/unidock/src/ocr.rs:88-107`, `crates/core/src/ocr_plan.rs:44-53` и `adapters/host/projections/tables.py:55-96` строго отклоняют такие записи.
   - `engines/ocr/method.lock` пропускает активные модули рантайма (`adapters/ocr/layout/trust.py`, `tiling.py`, `adapters/ocr/cascade/evidence.py`).
   - Исправленные ячейки (`cell_line`/`cell_block`/`cell_symbol`) помечаются в `scoring.py:197` как `conflict=True`, вызывая ложные эскалации.
   - `benchmarks/ocr/matrix.py:152-162` перерастеризует страницу без `skew_deg`-дескью и передаёт в `CriticV2` смещённые кропы.
2. **Инверсия границ, 3-сторонний цикл и дублирование примитивов:**
   - Продуктовая сборка страниц, арбитраж чтений ячеек и Pass-2 консенсус ориентации живут внутри `benchmarks/corpus/` (`snapshot_visual*.py`) и `benchmarks/ocr/matrix.py`.
   - Внутри `adapters/ocr/` сложился 3-сторонний цикл `cascade <-> engines <-> layout`, 5 расходящихся арбитров чтений ячейки, 14 парсеров `Decimal`, 6 детекторов `mixed_script`, 6 flood-fill циклов и 4 фабрики `InferenceSession` (причём `paddle_onnx.py:240` не задаёт детерминистичные флаги ORT).
   - В `tools/eval/table_audit.py:112` обнаружен хардкод единиц (`шт`, `м2`, `кг`), в `tools/learning/train.py:103` — фолбэк `"," in label`, в `tools/learning/dev_cohort.py:186` — плейсхолдер 192×48 вместо реальных кропов.
3. **Обход реестров и расхождение Rust ↔ Python:**
   - `EngineRegistry`, `recognize_table_grid()` / `verify_tsr_grid()`, `crates/doc-geom` и `crates/verifier-core` обходятся живым локальным OCR-путём; `symbol_probe.py:19` держит глобальный `_SESSIONS_CACHE`; `tools_config.py:29` импортирует `cli_live` напрямую; `HybridCascadeExecutor` дублирует ветку `self.agents` помимо `AgentFacade`.

## Целевая архитектура и структура каталогов

Ацикличный направленный граф слоёв (`schemas -> adapters/common -> adapters/ocr/contracts -> engines -> {geometry, detection, verification, arbitration} -> assembly -> cascade -> service -> benchmarks/tools`):

- **`adapters/common/`** — единый источник истины для чистых примитивов: `numeric.py` (`Decimal` + 4-state), `text.py` (`mixed_script`, baseline ordering), `bbox.py` (`iou`, `token_cut_ratio`, upright rotation), `cc.py` (единый flood-fill/1D morph), `onnx_factory.py` (детерминистичный `SessionOptions` + `SHA256SUMS`).
- **`adapters/ocr/contracts/`** — чистые неизменяемые датаклассы без тяжёлых зависимостей: `PageGeometryContext`, `ReadingCandidate`, `VerificationReceipt`, `ArbitratedReading`, `TableGrid`, `ObservationWireCodec` (`ocr/1` ↔ `ocr/2`).
- **`adapters/ocr/engines/`** — открытый dict-based `ToolsConfig`, единый `EngineRegistry` (включая `EslavLineRecognizer` без глобального `_SESSIONS_CACHE`), полный отказ от прямых `cli_live`-адаптеров вне `adapters/providers/`.
- **`adapters/ocr/geometry/seals/`** — реестр `SealPipeline` (детекторы + фильтры, без цикла `color.py <-> mono_seal.py`) и декларативный `GeometryPolicy`.
- **`adapters/ocr/detection/filters/`** — реестр `GridFilterPipeline` + `GridFilterPolicy` (`outer_frame`, `stacked_split`, `edge_trim`, `phantom_axes`, `cad_region`, `quality_gate`) с трассировкой решений (`StageTrace`).
- **`adapters/ocr/verification/symbol_probes/`** — реестр `SymbolProbeRegistry` (каждый зонд возвращает типизированный `VerificationReceipt`) + единое кэширование `CellCleanResult` (без 3× повторной обрезки рамок).
- **`adapters/ocr/arbitration/`** — `RetryTriggerRegistry` + единый `ReadingArbiter` (различает `verified_repair` и `unresolved_conflict`, убирая 5 расходящихся копий).
- **`adapters/ocr/assembly/`** — перенос `page_blocks.py` (декомпозиция 275-строчной функции), `volume_consensus.py`, `photo_gate.py` и `stitching/` из `benchmarks/` и `layout/`.
- **`adapters/ocr/service/`** — `page_pipeline.py` (возвращает `PageObservationResult` с `rectified_rgb` и `TransformDag` без повторной растеризации) и тонкий `socket_server.py`.

## Объём работ

### Фаза P0 — Контракт Python ↔ Rust, замыкание `method.lock` и разрыв циклов
- Реализовать `adapters/ocr/contracts/wire.py` (`ObservationWireCodec`) с разделением `readings` (строго `OcrProfile`) и `secondary_readings`/`resolution`; синхронизировать `bins/unidock/src/ocr.rs`, `crates/core/src/ocr_plan.rs`, `schemas/ocr/v2/observation.json` и `adapters/host/projections/tables.py` (поддержка `seal`, мультитаблиц и `resolution`).
- Включить `trust.py`, `tiling.py`, `evidence.py` и новые модули в `engines/ocr/method.lock` и добавить AST-тест транзитивного замыкания.
- Вынести `adapters/common/{numeric,text,bbox,cc,onnx_factory}.py` (починить детерминистичные флаги ORT в `paddle_onnx.py`), убрать хардкод единиц из `tools/eval/table_audit.py:112` и `"," in label` из `tools/learning/train.py:103`.
- Ввести `adapters/ocr/contracts/` и разорвать 3-сторонний цикл `cascade <-> engines <-> layout`.

### Фаза P1 — Реестры, перенос сборки из `benchmarks/` и единый `EngineRegistry`
- Перенести сборку блоков, арбитраж чтений и Pass-2 консенсус ориентации из `benchmarks/corpus/` и `benchmarks/ocr/` в `adapters/ocr/{arbitration,assembly}/`; разбить `assemble_pdf_page_blocks` (275L) на связные этапы (`<= 60L`).
- Внедрить единый `ReadingArbiter` → `ArbitratedReading` во всех 5 потребителях и починить `scoring.py:197` (`verified_repair` ≠ `conflict`).
- Разложить `ruled_filters.py`, `retry.py`, `symbol_probe.py` и `seals/` на реестры (`GridFilterPipeline`, `RetryTriggerRegistry`, `SymbolProbeRegistry`, `SealPipeline`) + `@dataclass(frozen=True)` политики и кэш `CellCleanResult`. В рамках этих реестров (без новых костылей) закрыть 4 точечных дефекта из `iter7/summary.md`:
  - `edge_trim`: не обрезать узкую крайнюю левую колонку `№` с вертикальной рамкой (`DRAWING-002 p1`, `SCAN-003 p5/p7/p9`);
  - `RetryTriggerRegistry`: корректный приоритет неизвестного символа (`priority=-1`) выше `has_edge_ink_bleed` (`priority=0`) (`JOURNAL-001 p2 r33..r38`);
  - `GridFilterPipeline` / `cv_lines`: защита внутренних вертикалей `c1|c2`/`c5|c6` (`SSR-002 p1`, `SSR-001 p1`, `SSR-003 p2`), отсечение подписей ниже 2-строчной таблицы (`SSR-001 p2`), недопущение схлопывания страницы в мега-таблицу (`AOSR-001`), разрыв `SCAN-003 p6` и ложного разрыва строки `r14` (`JOURNAL-001 p3`);
  - `ReadingArbiter` + `scoring.py`: `verified_repair` ≠ `conflict` (снижение ложных эскалаций в `ocr-matrix.md` с `82.9%` до целевого `< 20%`).
- Сохранять `PageGeometryContext` (`rectified_rgb` + `TransformDag`) в `page_pipeline.py` (починить перекошенные кропы в `matrix.py`), зарегистрировать `eslav` в `EngineRegistry`, перевести `ToolsConfig` на открытый словарь и перевести `HybridCascadeExecutor` полностью на `AgentFacade`.

### Фаза P2 — Единый TSR-путь, паритет Rust/Python и чистота `tools/learning/`
- Объединить `detect()`, `detect_multi()` и `recognize_table_grid()` в единый `TableRecognitionPipeline` с подключением Channel A векторов из Rust и 6 инвариантов `verify_tsr_grid()`.
- Устранить расхождение `crates/doc-geom` / `crates/verifier-core` с Python-реализациями (единый раннер или перекрёстные golden parity-тесты).
- Перевести `tsr_edge_trainer.py` на `tools/learning/isolate.py`, убрать `if __package__:`-хак в `train.py`, заменить плейсхолдер-кроп в `dev_cohort.py:186` на реальные кропы ячеек, заменить `target/e05` на `UNIDOCK_MODELS_DIR` / `target/models/`.
- Добавить 7 автоматических AST/контрактных тестов в `tests/unit/test_package_boundary.py` и `tests/unit/test_ocr_wire_contract.py` (замыкание `method.lock`, ацикличность DAG, запрет приватных межпакетных импортов и `cli_live` вне `providers/`, единая фабрика ORT, раундтрип Rust ↔ Python, ratchet сложности функций).

## Критерии приёмки

- Раундтрип `local.observe()` (включая `seal`, мультитаблицы, `cell_symbol`/`eslav`) проходит `bins/unidock/src/ocr.rs::decode_with_outcome()`, `schemas/ocr/v2/observation.json` и `adapters/host/projections/tables.py` без ошибок.
- `test_method_lock_covers_ocr_runtime_closure` и `test_ocr_subpackage_dag_is_acyclic` зелёные; `adapters/ocr/` ацикличен; в `benchmarks/` нет продуктовой логики сборки/арбитража.
- Все 7 новых проверок границ и `./tests/verify.sh` проходят офлайн; 0 регрессий на 71-документном аудите корпуса (`passed`, `critical_mismatches`, `topology_diffs`, `teds_struct`) и подтверждённое падение ложных эскалаций в `ocr-matrix.md`.
- По завершении и прохождении всех ворот каталог `backlog/core-architecture-and-extensibility-audit/` и временный отчёт `target/reports/architecture-audit-iter7.md` удаляются, а `backlog/README.md` пересортировывается под следующий приоритет (`T20`).

## Чеклист

- [ ] P0.1: `ObservationWireCodec` (`ocr/1` ↔ `ocr/2`) + раундтрип-синхронизация `bins/unidock/src/ocr.rs`, `ocr_plan.rs` и `adapters/host/projections/tables.py`
- [ ] P0.2: Полнота `engines/ocr/method.lock` (`trust.py`, `tiling.py`, `evidence.py`, новые модули) + AST-тест транзитивного замыкания
- [ ] P0.3: Выделение `adapters/common/{numeric,text,bbox,cc,onnx_factory}.py` + детерминистичные флаги ORT в `paddle_onnx.py` + чистка `table_audit.py` и `train.py`
- [ ] P0.4: Введение `adapters/ocr/contracts/` и разрыв 3-стороннего цикла `cascade <-> engines <-> layout`
- [ ] P1.1: Перенос сборки блоков, арбитража и консенсуса ориентации из `benchmarks/` в `adapters/ocr/{arbitration,assembly}/`
- [ ] P1.2: Единый `ReadingArbiter` (`ArbitratedReading`) + исправление ложных конфликтов `verified_repair` в `scoring.py`
- [ ] P1.3: Реестры `GridFilterPipeline`, `RetryTriggerRegistry`, `SymbolProbeRegistry`, `SealPipeline` + `*Policy` датаклассы + кэш `CellCleanResult`
- [ ] P1.4: `PageGeometryContext` в `page_pipeline.py` (фикс кропов `matrix.py`), `eslav` в `EngineRegistry`, открытый `ToolsConfig` и 100% `AgentFacade` в `HybridCascadeExecutor`
- [ ] P2.1: Единый `TableRecognitionPipeline` (Channel A + `GridFilterPipeline` + `verify_tsr_grid`)
- [ ] P2.2: Паритет / консолидация `crates/doc-geom` и `crates/verifier-core` с Python-адаптерами
- [ ] P2.3: Унификация `tools/learning/` (`isolate.py`, реальные кропы в `dev_cohort.py`, удаление `target/e05`)
- [ ] P2.4: 7 новых AST/контрактных проверок в `test_package_boundary.py` / `test_ocr_wire_contract.py` + полный `./tests/verify.sh` + закрытие 4 регрессий `iter7/summary.md` + удаление `backlog/core-architecture-and-extensibility-audit/` и `target/reports/architecture-audit-iter7.md` с пересортировкой `backlog/README.md`
