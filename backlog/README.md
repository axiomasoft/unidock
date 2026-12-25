# Бэклог задач unidock

[Документация](../docs/README.md) · [Сводка готовности](../docs/reference/readiness.md) · [Стандарт структуры](../docs/architecture/repo-standard.md)

Каждая задача ведётся в отдельном каталоге `backlog/{slug}/` (`kebab-case`) с обязательным файлом `README.md` (цель, контекст, архитектурные решения, объём работ, критерии приёмки и чеклист `- [ ]`). Опциональные дополнительные файлы допускаются внутри каталога задачи. После завершения и проверки задача удаляется (история сохраняется в Git).

> **Источник плана:** синтез 13 исследований волны 2 (`artifacts/research/25.12.2026/outputs/01.md`..`13.md`) и сверка с живым кодом на `HEAD` и законами [AGENTS.md](../AGENTS.md) (L0). Поскольку `artifacts/` не версионируется в Git, пути к отчётам и к ещё не созданным файлам указаны в виде инлайн-кода.

## Синтез целевой архитектуры (`01`–`13` ↔ `HEAD`)

1. **Ядро и надёжность (Rust 1.99.1 + PG 19.0):** 5-эшелонная верификация (`Quint` + `quint-connect` + ночной `TLC` с WF, `Kani` + `Miri Tree Borrows` + `cargo-cga`, 2-контурный DST `turmoil` + Wire-v3 proxy `08006` + `fail-rs` + `LazyFS` + `dm-flakey` + `Elle`, 11 фазз-таргетов `bolero`/`LibAFL` + `cap::Cap`). Отказ от синглтона `lib_gate FOR SHARE/UPDATE` в пользу 3-уровневых `pg_advisory_xact_lock*`. Усиление `reader-worker` (`memfd_create` + `fallocate` + `F_ADD_SEALS`, `SECCOMP_RET_KILL_PROCESS`, Landlock, `cgroup v2` fail-closed).
2. **Document IR и PG 19:** Вариант C — плотные слои в запечатанных `lib_block (zstd1, STORAGE EXTERNAL)`, разреженные уточнения append-only в `lib_ir_overlay` на неизменяемый `address/1`; вынос всех `png1` и записей `> 1 МиБ` в `lib_blob` + `lib_ir_raster_ref`; структурный граф `lib_ir_node`/`lib_ir_edge` и `lib_page_summary` (`early cutoff`); гибридный поиск (`PG_UNICODE_FAST`, `dict_int`, `fs.ru_tech`, UTS #39 `confusable_key`, `code_tokens`, СИ `NUMERIC`, `GIN fastupdate=off`).
3. **Нативные форматы и песочница PDF:** Pure-Rust Gatekeeper в `reader-worker` (`hayro-syntax 0.7.2` + `OCMD /VE` + GState/векторы + `/Sig` diff + 12 гейтов доверия `G0–G11`) + отдельный одноразовый `pdf-render-worker` (`libpdfium.a` без V8/XFA, `PdfiumCustomFontProvider`). Дооснащение потоковых Rust `XLSX`/`ODS`/`XLSB` (`BIFF12` поверх `SstArena`), 2-уровневый аудитор формул (`formualizer-parse` + `Decimal(prec=256)` и опциональный `Formualizer 0.18.0`), вынос сметных форматов (ГГЭ XML `3.01`, КА `4.02`, ПЗ `4.01`, ФНС КС-2/КС-3 `1.00`, `GSFX`, `АРПС 1.10`) строго в `extensions/estimates/`.
4. **Геометрия, TSR и многостраничность:** инверсия `SO(2)` (`deskew ±45° mod 90°` `LSD+FFT` → `PP-LCNet_x1_0_doc_ori` → 3-уровневая смешанная ориентация → `DLT` + `UVDoc` dewarp с 4-угловым якобианом и откатом → 2-веточный RGB-конвейер Бера–Ламберта с защитой запятых и минусов → однопроходный `Mitchell–Netravali`, `transform/2 < 0.00051 pt`). Трёхканальный TSR $O(R+C)$ (`вектор` + `CV/LSD` + `TATR-v1.1-All` / `borderless`) + `HiGHS MILP` + `ink-aware assignment` + `tsr-grid/1` (`UIR`). 6-ступенчатая сборка 500–2000 стр. (`dedup` с `Decimal`-Jaccard `1.00`, `Misra–Gries`, `HodgeRank` + `MWFAS` + `Open-Path MILP`, `missing_page_gap`, 3-уровневый PSS, вертикальная и горизонтальная 15–25 колоночная склейка, `python-crfsuite` + FSM + `TableVision Gate` в `extensions/estimates/`).
5. **Локальный ML/OCR и гибридный каскад VLM:** замена `Tesseract lstmtraining` и 1-битной Keras/LiteRT CNN на `PP-OCRv6` (`metrika-labs/PP-OCRv6_rec_cyrillic`, fallback `eslav_PP-OCRv5_mobile_rec`) поверх `OpenVINO FP32`/`ORT` + условный 2-й голос (`PARSeq-Russian ONNX` / `Tesseract 5.5.5`) + `MultiTaskCellCriticV2` (`48×192×3` RGB, ONNX/OpenVINO FP32, `< 5 мс/кроп`). Отказ от `DeepSeek-OCR-2` в пользу офлайн vLLM-пары `PaddleOCR-VL-1.6/1.8` (Apache-2.0, L3a) + `Qwen3-VL-4B/8B-Instruct` (Apache-2.0, `-Instruct` only, L3b). `Blind-First` (запрет передачи OCR-гипотез и соседних чисел), `Contact-Sheet 3×3` (нецифровой SoM) / `Two-Scale Same-Turn CPI`, `Observation-First`, `2-Pass VoI-MCKP` + `USD8Wallet` (`max_retries=0`), 3-уровневый `RouteIdentityMonitor`, `Exact Unlearning` по `family_id` (`tenant-LoRA` / переобучение от `v0` / `SISA`).
6. **Глобальная математика, калибровка и модули `D12`:** 4-уровневый детерминированный верификатор (отказ от float-MILP из-за `trickle-flow`; префильтр M1–M7 в $\mathbb{Q}$ → HC4-revise в `crates/verifier-core/` → `QuickXplain` + HS-Tree на `OR-Tools CP-SAT v9.15+` `num_workers=1` и `SCIP 10.0 Exact` → `No Silent Imputation`). 3-слойный скорер (`veto` → `LightGBM 4.7.0` → `Beta`/`IVAP`) + `Mondrian Cluster-LTT` по `family_id` (строгое `c > λ`, `fail-closed` при нехватке семейств) + `GRC` для VLM + `e-CUSUM`. `DomainModule v2` (4 барьера `narrowing_only`: `biscuit-auth`, `FORCE RLS`, изолированный воркер, `Proof & Coverage Gate` + `pol_derived_lineage`; CI-запрет скрытых regex `TID251` + `sys.addaudithook`; безрегулярный стек `USER2-small`/`rubert-tiny2` + `LightGBM` + `CRF` + `daachorse` + `GLiNER2` + `Grounded Verifier`).
7. **Верификация и приёмка:** доменно-нейтральный параметрический хаос-генератор `tools/chaos_gen/` (12 осей, `< 0.00051 pt`), 10 мутационных тестов валидатора (`M1–M10`), усиленный компаратор (5-компонентный вектор вето Уровня 1 + DAG порядка + `swap-A/B` Уровня 2 + 50-парный `comparator_meta_eval_v1`, вывод `NW F1` из стоп-гейтов), `Pure Double-Blind Gold Core (25–30%)` + кросс-семейный `silver` + `5–10%` приманок, 4-канальный `Krippendorff α`, `Cluster-Robust StratPPI++` + `Betting E-Process` + `Holm`/`BH`, подписанный `release-quality-passport/1.json`.

### Разрешение коллизий между исследованиями, живым `HEAD` и законами `AGENTS.md`

| Коллизия / расхождение | Принятое единое решение |
|---|---|
| Слот-план append-only миграций PG 19 (`001..010` неизменяемы) | `011_gate_advisory_pitr_rls.sql` ([задача 1](core-concurrency-sandbox-verification/README.md)) → `012_ir_overlays_graph_search.sql` ([задача 2](document-ir-pg19-evolution/README.md)) → `013_pol_calibration_cert.sql` ([задача 11](calibrated-uncertainty-clustered-ltt-drift/README.md)) → `014_pol_derived_lineage.sql` ([задача 12](domain-modules-v2-isolation-extraction/README.md)) |
| Префиксы таблиц PG 19 (`ir_*` в `01.md`, `cal_*` в `10.md`) | Строго 6 разрешённых L0 префиксов (`lib_`/`wrk_`/`pol_`/`hst_`/`srch_`/`rev_`): `lib_ir_node`, `lib_ir_edge`, `lib_ir_overlay`, `lib_ir_raster_ref`, `fs.pol_stratum_certificate` |
| Расхождение PK/колонок в SQL-черновиках `01.md`/`04.md` | Стыковка с реальным DDL: `lib_snapshot(snap)`, `lib_part(snap, part, reason)`, `lib_block(snap, part, n, body)`, `lib_link(src, a, dst, b, relation, method, certainty)`, `srch_generation(gen)`, `srch_entry(gen, snap, ref, fragment)`, `srch_observation_number(gen, snap, ref, fragment, ordinal)`, `fs.ru_unaccent` |
| `DeepSeek-OCR-2` на `HEAD` vs вердикт `03`/`07`/`08` | Отказ от `DeepSeek-OCR-2` как основного L3 (петли до `14.6%`, языковые галлюцинации `90%→20%`); переход на `PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct` |
| `Keras/LiteRT` 1-битная CNN в `08.md` vs `07.md` | Унификация на `MultiTaskCellCriticV2` (ONNX/OpenVINO FP32, `48×192×3` RGB, `< 5 мс/кроп`) и удаление `tesseract lstmtraining` |
| Доменные утечки ядра на `HEAD` (L0 #1) | Удалить `detect_gge_profile` из `crates/readers/src/office/ods.rs`, вынести `crates/readers/src/office/gsfx.rs` в `extensions/estimates/`, убрать русские единицы `UNIT`/`_DEFAULT_UNIT_RE` из `adapters/ocr/layout/ruled.py` и `adapters/ocr/pipeline/document.py`; генераторы в `tools/learning/` и `tools/chaos_gen/` строго доменно-нейтральные |
| Потолки `1024` стр. / `4096` строк / `16 МиБ` PDF на `HEAD` | Снять в `crates/core/src/ocr_plan.rs`, `crates/readers/src/office/pdf.rs`, `adapters/ocr/engines/{local,worker}.py`, `schemas/ocr/v1/observation.json` |
| Вложенные таблицы vs замороженный `schemas/v1/address.json` | Использовать уже существующий селектор `{"kind": "nested_table_cell", "path": [...]}` (не ломая `additionalProperties: false` в `{"cell": ...}` и SHA-256 `D18 v1`) |
| `Blind-First` и анти-инфляция уверенности vs `HEAD` | Удалить сериализацию `ocr_candidates`/`neighbors`/`conflict_card` из `adapters/ocr/cascade/evidence.py`, OCR-подсказки из `adapters/providers/transports/cli_live.py` и бонус `+0.05` из `adapters/ocr/cascade/confidence.py:129-131` |
| Калибровка vs приёмка (`10.md` vs `13.md`) | Строгое разделение когорт: `development` (`F ≥ 149–252` семейств/страту для PAC `Cluster-LTT`) ≠ `evaluation` (`60+` семейств по Нейману `6/6/8/14/11/6/4/5` только для независимой приёмки) |

## Граф зависимостей (6 волн, 16 задач)

```mermaid
flowchart TD
    T01["01. core-concurrency-sandbox-verification (011)"]
    T02["02. document-ir-pg19-evolution (012)"]
    T03["03. pdf-internals-gatekeeper-render-sandbox"]
    T04["04. spreadsheets-formulas-core-neutrality"]
    T05["05. scan-geometry-reversible-pipeline"]
    T06["06. hybrid-table-structure-recognition"]
    T07["07. multipage-stitching-and-pss"]
    T08["08. local-ml-ocr-and-exact-unlearning"]
    T09["09. blind-first-vlm-cascade-and-routing"]
    T10["10. global-math-verification-solver"]
    T11["11. calibrated-uncertainty-clustered-ltt-drift (013)"]
    T12["12. domain-modules-v2-isolation-extraction (014)"]
    T13["13. synthetic-chaos-benchmark-and-eval-hardening"]
    T14["14. gpu-hybrid-qualification"]
    T15["15. d15-independent-acceptance"]
    T16["16. e14-physical-deletion-signoff"]

    T01 --> T02
    T01 --> T03
    T01 --> T04
    T01 --> T16
    T02 --> T03
    T02 --> T04
    T02 --> T05
    T02 --> T07
    T02 --> T10
    T02 --> T12
    T02 --> T16
    T03 --> T05
    T03 --> T06
    T03 --> T13
    T04 --> T12
    T04 --> T13
    T05 --> T06
    T05 --> T08
    T06 --> T07
    T06 --> T08
    T07 --> T09
    T07 --> T10
    T07 --> T15
    T08 --> T09
    T08 --> T11
    T08 --> T14
    T09 --> T10
    T09 --> T11
    T09 --> T14
    T10 --> T11
    T10 --> T12
    T10 --> T15
    T11 --> T12
    T11 --> T13
    T11 --> T14
    T12 --> T13
    T12 --> T15
    T13 --> T15
    T14 --> T15
```

## Последовательный реестр задач (16 задач)

| № | Волна | Задача | Источники | Зависит от | Ключевой результат |
|---:|---|---|---|---|---|
| 1 | 1 | [core-concurrency-sandbox-verification](core-concurrency-sandbox-verification/README.md) | `11`, `01` §6 | — | Миграция `011`, advisory-locks вместо синглтона `lib_gate`, `memfd`+`KILL_PROCESS`+Landlock, `cgroup v2` fail-closed, `Quint`/`Kani`/`turmoil`/`bolero` |
| 2 | 1 | [document-ir-pg19-evolution](document-ir-pg19-evolution/README.md) | `01`, `04` §4.6, `05` | 1 | Миграция `012`, `lib_ir_*` оверлеи и граф, вынос `png1` в `lib_blob`, поиск `PG_UNICODE_FAST`+СИ, снятие потолка `1024` стр. |
| 3 | 2 | [pdf-internals-gatekeeper-render-sandbox](pdf-internals-gatekeeper-render-sandbox/README.md) | `05`, `03` (Кан. A) | 1, 2 | Pure-Rust Gatekeeper (`hayro-syntax`, `OCMD /VE`, GState/векторы, `/Sig` diff) + `pdf-render-worker` (`libpdfium.a`), 12 гейтов `G0–G11`, 10 ловушек |
| 4 | 2 | [spreadsheets-formulas-core-neutrality](spreadsheets-formulas-core-neutrality/README.md) | `06`, `02`/`03` (`UNIT`) | 1, 2 | Очистка утечек `ods.rs`/`gsfx.rs`/`ruled.py`, потоковые Rust `XLSX`/`ODS`/`XLSB`, 2-уровневый аудитор формул `Decimal`, ГГЭ/КС-2/GSFX/АРПС в `extensions/` |
| 5 | 3 | [scan-geometry-reversible-pipeline](scan-geometry-reversible-pipeline/README.md) | `02` | 2, 3 | `crates/doc-geom`, `deskew ±45°` (`LSD+FFT`), `PP-LCNet` ориентация 3 уровней, `DLT`+`UVDoc` с откатом, 2-веточный RGB-конвейер, `transform/2 < 0.00051 pt` |
| 6 | 3 | [hybrid-table-structure-recognition](hybrid-table-structure-recognition/README.md) | `03` | 3, 5 | 3-канальный TSR (`vec`+`CV/LSD`+`TATR-v1.1-All`/`borderless`), `HiGHS MILP`, `ink-aware`, `tsr-grid/1` (`UIR`), цель `≥ 92/109` PDF-полей |
| 7 | 3 | [multipage-stitching-and-pss](multipage-stitching-and-pss/README.md) | `04` | 2, 6 | 6-ступенчатая сборка 500–2000 стр., `dedup`, `HodgeRank`+`MWFAS`+`missing_page_gap`, 3-уровневый PSS, верт./гор. склейка, CRF+FSM `TableVision Gate` |
| 8 | 4 | [local-ml-ocr-and-exact-unlearning](local-ml-ocr-and-exact-unlearning/README.md) | `07` | 5, 6 | `PP-OCRv6` (`OpenVINO FP32`) + 2-й голос, `MultiTaskCellCriticV2`, 2-контурное обучение (LoRA от `v0`), синтетика, `Exact Unlearning` (`SISA`), Холм–Бонферрони |
| 9 | 4 | [blind-first-vlm-cascade-and-routing](blind-first-vlm-cascade-and-routing/README.md) | `08`, `07`, `03` | 7, 8 | `Blind-First` + `#E5E7EB`, `Contact-Sheet 3×3` / `Two-Scale CPI`, `vlm-slot.json`, `2-Pass VoI-MCKP` + `USD8Wallet`, `RouteIdentityMonitor`, `engines/vlm-gpu/` |
| 10 | 4 | [global-math-verification-solver](global-math-verification-solver/README.md) | `09` | 2, 7, 9 | `math-graph/1` и `math-audit/1`, префильтр M1–M7 в $\mathbb{Q}$, `crates/verifier-core` HC4-revise, `QuickXplain` + `CP-SAT`/`SCIP 10.0 Exact`, `No Silent Imputation` |
| 11 | 4 | [calibrated-uncertainty-clustered-ltt-drift](calibrated-uncertainty-clustered-ltt-drift/README.md) | `10`, `07`, `08`, `12` | 8, 9, 10 | Миграция `013` (`pol_stratum_certificate`), `LightGBM`+`Beta`/`IVAP`, `Mondrian Cluster-LTT` (`c > λ`), `GRC` для VLM, `e-CUSUM`, удаление `+0.05` |
| 12 | 5 | [domain-modules-v2-isolation-extraction](domain-modules-v2-isolation-extraction/README.md) | `12`, `06` | 1, 2, 4, 10, 11 | Миграция `014` (`pol_derived_lineage`), `DomainModule v2`, 4 барьера `narrowing_only` (`biscuit-auth`, `FORCE RLS`), `TID251`+`addaudithook`, ML-модули без `re` |
| 13 | 5 | [synthetic-chaos-benchmark-and-eval-hardening](synthetic-chaos-benchmark-and-eval-hardening/README.md) | `13`, `10` | 3, 4, 11, 12 | `tools/chaos_gen/` (12 осей), 10 мутантов `M1–M10`, усиленный компаратор (`swap-A/B`, DAG, 50 пар), 4-канальный `α`, `CR-StratPPI++`, `E-Process`, паспорт качества |
| 14 | 6 | [gpu-hybrid-qualification](gpu-hybrid-qualification/README.md) | `03`, `07`, `08`, `10`, `11`, `13` | 1, 8, 9, 11 | Натурная аттестация `engines/vlm-gpu/` (`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`), живая приёмка `E08` (`USD-8`, `08006`), TCO-замер, кросс-семейность |
| 15 | 6 | [d15-independent-acceptance](d15-independent-acceptance/README.md) | `13`, `10` | 7, 10, 12, 13, 14 | Закрытые 60+ семейств по Нейману (`25–30%` слепое ядро + кросс-семейный `silver` + приманки), 4-канальный `α`, `CR-StratPPI++`/`E-Process`, паспорт качества, допуск `E05` |
| 16 | 6 | [e14-physical-deletion-signoff](e14-physical-deletion-signoff/README.md) | `11`, `01` | 1, 2 | Финальное операционное подписание `D13`/`E14` после проверки PITR-якоря, `LazyFS`/`dm-flakey`, DEK-согласованности `lib_ir_raster_ref` и `HoldAlwaysBlocksDelete` |
