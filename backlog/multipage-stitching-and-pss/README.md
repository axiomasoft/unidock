# Межстраничная сборка (500–2000 стр.), горизонтальная склейка и PSS

- **Позиция:** Задача 7 (Волна 3 — геометрия, таблицы и многостраничность)
- **Зависит от:** [document-ir-pg19-evolution](../document-ir-pg19-evolution/README.md), [hybrid-table-structure-recognition](../hybrid-table-structure-recognition/README.md)
- **Разблокирует:** [blind-first-vlm-cascade-and-routing](../blind-first-vlm-cascade-and-routing/README.md), [global-math-verification-solver](../global-math-verification-solver/README.md), [d15-independent-acceptance](../d15-independent-acceptance/README.md)
- **Источники:** `artifacts/research/25.12.2026/outputs/04.md`

## Цель

Заменить хрупкое правило продолжения таблицы (`≤ 1%` отклонения ширины и строго равное число колонок) 6-ступенчатым конвейером сборки документов объёмом `500–2 000` страниц: дедупликация с `Decimal`-верификатором, потоковые колонтитулы и мутирующие шапки, восстановление перепутанных страниц и барьер `missing_page_gap`, 3-уровневая сегментация составных PDF (PSS), вертикальная и горизонтальная (`15–25` колонок) склейка таблиц и `CRF + FSM + TableVision Gate` в `extensions/estimates/`.

## Контекст и сверка с `HEAD`

- `adapters/ocr/layout/grid.py::continuation` требует строго `len(left) == len(right)` и `abs(a - b) <= 0.01`.
- `adapters/ocr/pipeline/document.py` использует фиксированный Hamming `threshold=0.45` без мутации `schema_epoch`; `adapters/ocr/pipeline/incremental.py` хранит `IncrementalDag` только в памяти без персистентного `lib_page_summary`.
- `extensions/estimates/engine/stitcher.py` склеивает лишь простой случай «прекурсор без чисел → сирота на P+1» (без `SUB_PAGE_CF`/`BF`, без оторванных ресурсов и без `Decimal TableVision Gate`).
- **Критическая стыковка с DDL (`migrations/pg19/001_lib.sql`):** писать связи строго в реальные колонки `fs.lib_link(src, a, dst, b, relation, method, certainty)` (с предварительной регистрацией якорей в `fs.lib_anchor(snap, ref)`), а причины дыр — в реальную колонку `lib_part.reason` (`CHECK` требует `blocks IS NOT NULL AND proof IS NOT NULL` для `state = 'gap'`). Не использовать отозванный из PG 19 GA `SQL/PGQ` и ошибочные имена колонок из черновика `04.md` §4.6!
- Имя модуля ТЗ на `HEAD` — `extensions/tz/` (не `extensions/specs/`).

## Архитектурные решения

### Принято (6-ступенчатый конвейер; `PageStructuralSummary` `2–4 КБ/стр.`, `4–8 МиБ` на 2000 стр.)
1. **2-ступенчатая дедупликация страниц (`duplicate_of`):** кандидаты за $O(N)$ (`SHA-256` растра ИЛИ `MinHash` `datasketch 2.1.0` Jaccard `≥ 0.85` ИЛИ `ImageHash 4.3.2` `pHash ≤ 6` и `dHash ≤ 6`) → жёсткий числовой верификатор (мультимножественный `Decimal`-Jaccard `= 1.00`, или `≥ 0.98` при точном совпадении кодов и итога). Дубль сохраняется (`keep`), но исключается из суммирования.
2. **Потоковые колонтитулы и мутирующие шапки за $O(N)$:** безрегулярный автомат `tokenize_num_slots` + `Lin Window (W=8)` + `Misra–Gries (k=64)`; повторные шапки `repeats_header_of` (`RapidFuzz ≥ 0.85` или прогрессия нумерации граф `1..M`); мутация схемы `schema_mutation_at` → новая `schema_epoch`; 2-проходная линковка глобальных модификаторов (`modifies_scope`, `footnote_ref_of`) без мутации сырых ячеек.
3. **Порядок перепутанных листов и барьер `missing_page_gap`:** кластеризация по колонтитулу/ориентации/X-сигнатуре → граф предшествования (пагинация `5.0`, перенос сумм `CF==BF` `4.0`, `№ п/п` `3.0`, перенос строки `1.5`, физ. порядок `0.25`) → кардинальный `HodgeRank` (при $\kappa_{\text{cyc}} > 0.25$ → fail-closed `order_conflict_gap`) → `MWFAS` (`LR-Reach-Rank`) + `Open-Path MILP` (`HiGHS`, `|C| ≤ 40`). Логистическая модель пропуска при `P(missing_page) ≥ 0.50` ставит `lib_part(state='gap', reason='missing_page_gap')` и `missing_gap_before` с **абсолютным запретом склейки через дыру**. (Семантический TSP NN / Pointer LSTM отвергнуты.)
4. **3-уровневая сегментация составного PDF (PSS):** Tier 1 ($O(N)$ CPU, структурные переходы + `/Outlines`) → Tier 2 (`Dual-Tower ONNX` + линейно-цепочечный CRF + 3-параметрическая Beta-калибровка + кластерный `HG-CRC` по `family_id`, `N_min = 30`) → Tier 3 (серая зона `2–8%` стыков: компактное `RICoT`-окно `w_max ≤ 6` в `gpu-hybrid`, fail-closed `boundary_ambiguous_gap` в `cpu-only`). (Zero-shot VLM для PSS отвергнуты.)
5. **Вертикальная и горизонтальная (`15–25` колонок) склейка таблиц:**
   - *Вертикальная:* детерминированный `Bounded-Anchor 1D MSAC-RANSAC` ($s\in[0.80,1.25], t\in[-0.20,0.20], \tau=0.008$) + `Huber IRLS` + `Semi-Markov Needleman-Wunsch` (`1:1`, `2:1_MERGE` с `inferred_border=true`, `1:2_SPLIT`, `1:0_DEL`, `0:1_INS`). Инлаеры `< 0.60` → `GAP_LOW_INLIERS`; $\bar{c} \le 0.25$ → `continuation_of`; `(0.25, 0.45]` → L3 / `schema_drift_gap`; `> 0.45` → разные таблицы.
   - *Горизонтальная (`overThenDown` / `downThenOver`):* `1D Y-Affine MSAC` у кромки стыка ($s_y\in[0.85,1.20], \tau=0.007$) + корреляция высот строк `r_h` + прогрессия нумерации граф + дедуп опорных левых колонок (`RapidFuzz ≥ 0.90` с записью всех `address/1` в `source_addresses[]`) + Semi-Markov NW по оси `Y`. При `Y-inliers < 0.70` или `r_h < 0.75` → fail-closed `horizontal_align_gap`.
6. **Предметная сборка строк в `extensions/estimates/engine/stitcher.py` (без `re`/`regex`):** `Linear-Chain CRF` (`python-crfsuite 0.9.12`) + 18-состояний FSM (`B_ITEM`, `I_ITEM_WRAP`, `I_RES_OZP/EM/ZPM/MAT/COEF`, `SUB_PAGE_CF/BF`, `DUP_CARRY_ROW`, `ORPHAN_GAP` и др.) + точный `Decimal(prec=256, ROUND_HALF_UP)` `TableVision Gate` (`Omit1`/`Dup1`, 4 статуса: `EXACT`, `SOURCE_DISCREPANCY`, `WITHHELD`, `UNVERIFIED`).
7. **Персистентность PG 19 и Salsa `early cutoff`:** использование `lib_summary_blob`/`lib_page_summary` (из миграции `012`), `ON CONFLICT DO SELECT`, `IGNORE NULLS`, `WITH RECURSIVE ... CYCLE` (лимит `depth < 2048`); пакетный коммит графа после внешнего OCR/VLM.

## Объём работ и целевые файлы

- Замена `adapters/ocr/layout/grid.py::continuation` → `adapters/ocr/layout/{column_align,horizontal_stitch}.py`.
- Новые/обновлённые модули ядра: `adapters/ocr/pipeline/{summary,dedup,page_order,pss,headers,incremental}.py` (каждый `≤ 500` строк; обновление `engines/ocr/method.lock`).
- Перевод `adapters/ocr/pipeline/document.py` на мутацию `schema_epoch` и экспорт непрерывных признаков дрейфа (нужно для [calibrated-uncertainty-clustered-ltt-drift](../calibrated-uncertainty-clustered-ltt-drift/README.md)).
- Переработка `extensions/estimates/engine/stitcher.py` на `python-crfsuite` + 18-состояний FSM + `TableVision Gate` (без `re`).
- Офлайн-пиннинг в `engines/` (`onnxruntime 1.32.0`, `python-crfsuite 0.9.12`, `datasketch 2.1.0`, `ImageHash 4.3.2`, `RapidFuzz`) с обязательной проверкой **SHA-256 колёс и `.pth`-файлов** (защита цепочки поставок) и лицензионным фильтром против AGPL.

## Критерии приёмки

- Вертикальная склейка: `Continuation F1 ≥ 0.95`, ложные слияния `< 1%`.
- Горизонтальная склейка (`15–25` колонок): `Horizontal Precision ≥ 0.98`.
- PSS: ложные слияния смет `< 0.5%`, `0` склеек через `missing_page_gap`.
- Целостность чисел: `0` двойного учёта дублей/подытогов, `0` тихих подгонов.
- Память графа на `N = 2 000` стр. `≤ 16 МиБ` (цель `4–8 МиБ`); внутренняя правка ячейки пересчитывает `0` рёбер `lib_link`.

## Открытые вопросы и риски

- Отсутствие публичного бенчмарка горизонтальной склейки `15–25` колонок — требуется отдельный синтетический и живой тест-набор.
- Холодный старт `HG-CRC` до накопления `N_min = 30` семейств на страту (повышенная доля `gap`/L3).
- В `extensions/tz/` отсутствуют вертикальные суммы (`Omit1`/`Dup1` недоступны) — защита опирается на геометрию, пагинацию и барьеры `gap`.

## Чеклист

- [x] Провести офлайн-пиннинг и аудит SHA-256 / `.pth` / лицензий для `python-crfsuite 0.9.12`, `datasketch 2.1.0`, `ImageHash 4.3.2`, `RapidFuzz`.
- [x] Реализовать `adapters/ocr/pipeline/summary.py`, `dedup.py` (`Decimal`-Jaccard `1.00`) и `headers.py` (`tokenize_num_slots`, `Lin Window`, `Misra–Gries`, `schema_epoch`, модификаторы).
- [x] Реализовать `adapters/ocr/pipeline/page_order.py` (`HodgeRank`, `order_conflict_gap`, `MWFAS`, `Open-Path MILP`, барьер `missing_page_gap`).
- [x] Реализовать 3-уровневый PSS в `adapters/ocr/pipeline/pss.py` (Tier 1 + Tier 2 `Dual-Tower ONNX`/CRF/Beta/`HG-CRC` + Tier 3 `RICoT` / `boundary_ambiguous_gap`).
- [x] Реализовать `adapters/ocr/layout/column_align.py` (`MSAC-RANSAC` + `Huber IRLS` + `Semi-Markov NW`) и `horizontal_stitch.py` (`15–25` колонок, `source_addresses[]`).
- [x] Подключить персистентный `lib_page_summary` (`early cutoff`) и запись рёбер строго в `fs.lib_link(src, a, dst, b, relation, method, certainty)` с `lib_anchor`.
- [x] Перевести `extensions/estimates/engine/stitcher.py` на `CRF + 18-state FSM + Decimal TableVision Gate` (без `re`); обновить `engines/ocr/method.lock`.
- [x] Пройти регрессию 13 краевых случаев (`500–2000` стр., `Continuation F1 ≥ 0.95`, `Horizontal Precision ≥ 0.98`, `0` склеек через дыру, `0` пересчётов `lib_link`).

## Фактический итог выполнения

- **Ветка:** `supervisor/multipage-stitching-and-pss` (база `0253fdb239fc7729c0e1e4afcab80e6f401e297c`)
- **Коммиты реализации (9 атомарных коммитов до фиксации карточки):**
  - `1bf3506` — `feat(engines,tools): pin stitching/PSS offline manifests and add wheel SHA-256/.pth/license auditor` (`engines/stitching/`, `engines/README.md`, `tools/audit_stitching_deps.py`).
  - `986811d` — `feat(ocr): implement PageStructuralSummary, O(N) Decimal dedup, streaming headers/epochs, and drift features` (`adapters/ocr/pipeline/{summary,dedup,headers,document,incremental}.py`).
  - `96c1aff` — `feat(ocr): implement HodgeRank/MWFAS/MILP page ordering, missing_page_gap barrier, and 3-tier PSS` (`adapters/ocr/pipeline/{page_order,pss}.py`).
  - `caccda9` — `feat(ocr): implement MSAC/Huber/Semi-Markov vertical column alignment and 15-25 col horizontal stitching` (`adapters/ocr/layout/{column_align,horizontal_stitch,grid}.py`).
  - `ceb102f` — `feat(ocr,pg): wire persistent lib_page_summary early cutoff and strict fs.lib_link/lib_anchor batch commits` (`crates/pg/src/storage/ir.rs`, `bins/unidock/tests/ir_evolution.rs`).
  - `a21b55c` — `feat(estimates,ocr): upgrade stitcher to 18-state CRF+FSM with Decimal TableVision Gate and update method.lock` (`extensions/estimates/model.json`, `extensions/estimates/engine/{stitch_crf,tablevision_gate,stitcher,extractor}.py`, `engines/ocr/method.lock` — 27 записей).
  - `56725c7` — `test(stitching,pss): add 13 edge-case regression suite for 500-2000p multipage stitching and PSS` (`tests/unit/test_multipage_stitching_and_pss.py` — `MP-01..MP-13`).
  - `cbcdce3` — `style(pg-tests): format ir_evolution multipage link test`.
  - `7199ff2` — `fix(pg): skip existing lib_anchor before trigger and register anchors prior to part close` (пропуск уже зарегистрированных `lib_anchor` до срабатывания триггера `open` из `007_library_tx.sql` и регистрация якорей страниц до `blocks::finish`).
- **Пройденные проверки:**
  - `python3 -B -m tests.check_repo` — OK (`backlog: 16 tasks`, `hygiene: OK`, `baseline: 4`, `migrations: 12`, `schemas: 31 (core: 19)`, `markdown: 50`, `local links: 342`, `errors: []`).
  - `python3 -B -m unittest tests.unit.test_package_boundary` — `12/12 OK`.
  - `python3 -B -m unittest tests.unit.test_multipage_stitching_and_pss tests.unit.test_ocr_learning_and_doc tests.unit.test_estimates_stitching tests.unit.test_estimates_domain tests.unit.test_estimates_pipeline tests.unit.test_domain_modules tests.unit.test_tsr_hybrid_suite tests.unit.test_ocr_cascade tests.unit.test_ocr_fields` — `63/63 OK` (включая `MP-01..MP-13`: `N = 2000` стр. `<= 16 МиБ`, `Continuation F1 >= 0.95`, `Horizontal Precision >= 0.98`, `0` склеек через `missing_page_gap`, `0` пересчётов `lib_link` при внутренней правке ячейки).
  - `cargo fmt --all --check` — OK.
  - `cargo clippy --locked --offline -p unidock-pg --all-targets -- -D warnings` — OK.
  - `cargo clippy --locked --offline -p unidock-cli --features lab --test ir_evolution -- -D warnings` — OK.
  - `cargo test --locked --offline -p unidock-pg` — `1 passed; 0 failed`.
  - Живой PostgreSQL 19.0 (`tests/cluster.sh cargo test --locked --offline -p unidock-cli --features lab --test ir_evolution`) — `3 passed; 0 failed` (`multipage_summary_early_cutoff_links_and_gap_barrier`, `ir_graph_overlays_raster_refs_summaries_and_pg19_features`, `benchmarks_b1_b2_b3_b5`).
  - `./tests/verify-database.sh` — OK (`12` миграций, идемпотентные сиды ядра и `estimates`/`tz`, `5000` ревизий, `6.114 ms`).
  - `python3 -B ops/scratch.py status` — без `stale`/`unmanaged` каталогов (exit `0`).
- **Честные внешние ограничения офлайн-хоста:**
  - Бинарные колёса `.whl` (`onnxruntime 1.32.0`, `python-crfsuite 0.9.12`, `datasketch 2.1.0`, `ImageHash 4.3.2`, `rapidfuzz 3.14.1`, `highspy 1.10.0`), внешние веса ONNX (`pss_dual_tower.onnx`) и GPU не установлены на этом офлайн-хосте (`in_git: false`). Реализованы полные детерминированные чисто-питоновские алгоритмы, fail-closed контракты/манифесты и `engines/stitching/SHA256SUMS`, аудитор цепочки поставок `tools/audit_stitching_deps.py` (сверка SHA-256, запрет `.pth`, лицензионный фильтр против AGPL/GPL/SSPL/BSL) и проверены mock-интеграции ORT/HiGHS (`MP-04`, `MP-06`, `MP-12`).
  - Вне области задачи зафиксировано предсуществующее замечание `clippy` на `bins/unidock/tests/dst_failpoints.rs:4` (неиспользуемый импорт `std::process::Command`) — файл не менялся.
  - Предсуществующий активный каталог супервизора в `tmp/` (`active`) не удалялся в соответствии с `AGENTS.md` §5.
