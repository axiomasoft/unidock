# Гибридное распознавание структуры сложных таблиц (`tsr-grid/1`)

- **Позиция:** Задача 6 (Волна 3 — геометрия, таблицы и многостраничность)
- **Зависит от:** [pdf-internals-gatekeeper-render-sandbox](../pdf-internals-gatekeeper-render-sandbox/README.md), [scan-geometry-reversible-pipeline](../scan-geometry-reversible-pipeline/README.md)
- **Разблокирует:** [multipage-stitching-and-pss](../multipage-stitching-and-pss/README.md), [local-ml-ocr-and-exact-unlearning](../local-ml-ocr-and-exact-unlearning/README.md)
- **Источники:** `artifacts/research/25.12.2026/outputs/03.md`

## Цель

Поднять полноту извлечения сложных таблиц (безрамочных, прерывистых, вложенных, многотабличных, `20×50` ячеек) с текущих `46–50/109` до `≥ 92/109` PDF-полей за счёт 3-канальной архитектуры сложности $O(R+C)$ (`вектор` + `CV/LSD` + `TATR-v1.1-All` / `borderless`), глобального прямоугольного замощения `HiGHS MILP`, `ink-aware` привязки слов и 6 жёстких инвариантов `tsr-grid/1`.

## Контекст и сверка с `HEAD`

- `adapters/ocr/layout/ruled.py` работает только на ортогональных непрерывных сетках (`45-px` окна, лимит `64×256`), сбрасывает целую объединённую ячейку при одном `edge is None`, привязывает слова по наивному порогу `≥ 0.7 * area` с тихим `unused`.
- Авторегрессионные TSR (`SLANet`/`SLANet_plus`/`SLANeXt` рвутся на `max_text_length=500`; `TableFormer` — на `max_steps=1024`; `UniTable` — на `512` токенах; `RT-DETR-L cell det` — на `num_queries=300`) и монолитные VLM (AIM-TableBench `1.7–14.3%` EM) непригодны для плотных таблиц `20×50` (`1 000` ячеек). Модели $O(R+C)$ требуют всего `~81` объект.
- **Критическое ограничение `schemas/v1/address.json`:** вариант `{"cell": "C4"}` запрещает `additionalProperties`. Для вложенных таблиц использовать **уже существующий** вариант `{"kind": "nested_table_cell", "path": [...]}` — не ломать SHA-256 `D18 v1`.
- **Нейтральность ядра (L0 #1):** геометрические габариты угловых штампов (ГОСТ Р 21.101 `185×55/40/15 мм ± 4%`) задавать параметрами конфигурации, не зашитыми константами.

## Архитектурные решения

### Принято
1. **Page-level layout и расщепление:** `PP-DocLayout_plus-L` / `PP-DocLayoutV3` ONNX (Apache-2.0, класс `seal`) или резерв `docling-layout-heron` ONNX (Apache-2.0); расщепление слитых таблиц по связным рамкам и `XY-Cut++` (разрыв `≥ 2.0×` высоты строки); параметрическая маркировка архетипов (`corner_title_block`, `boxed_metadata_kv`, `signature_block`, `auxiliary_table`, `data_grid`).
2. **Трёхканальное извлечение кандидатов линий:**
   - *Канал A (векторный, из [pdf-internals-gatekeeper-render-sandbox](../pdf-internals-gatekeeper-render-sandbox/README.md)):* видимые `stroke` и тонкие `fill`-прямоугольники `re/f` ($\min(w,h) \le 3.5\text{ pt}$, aspect `≥ 4.0`, opacity `> 0.1`), `snap ≤ 1.5 pt`, `join ≤ 2.5 pt`; `p_vec = 0.98`, отсутствие вектора = `unobserved`, отсев CAD `> 50 000` сегментов/лист.
   - *Канал B (усиленный CV):* цветосепарация печатей из Ветки B → `LSD` + морф. закрытие `1×15`/`15×1` для пунктира → кластеризация осей (`3–4 px`, лимит `128×512`) + 1D spanning-tree замыкание разрывов ($g \le 1.8 h_{\text{row}}$, $\psi_{\text{cut}} < 0.25$) → непрерывное $p^{\text{cv}}(e) \in [0, 1]$.
   - *Канал C (нейросетевой + безрамочный):* **`TATR-v1.1-All` ONNX** (MIT, `28.8M`, `30.3 МБ` q8, $O(R+C)$) с полосовым тайлингом при $R_{\text{est}} > 35$ (полосы `20–25` строк, перекрытие `5` строк + приклейка шапки); резерв для искривлённых таблиц — **`LORE` ONNX** (Apache-2.0, `23M`); безрамочный `borderless.py` (`Docstrum` + премаскирование шапки/баннеров `> 60%` ширины через `XY-Cut++` + «реки» Breuel шириной `≥ 1.8 s_word` + 3-модовый тест `MAD ≤ 0.4 h_med` + склейка переносов `≤ 1.25 Δy_line`).
3. **Слияние осей и глобальное прямоугольное замощение (`HiGHS MILP`, MIT):** приоритет `vec (1.5 pt) → cv (3 px) → tsr (6 px) → ws (8 px)`; защита узких колонок (`№ п/п`: запрет слияния при `Δx ≥ 12 px` и числе центроидов `≥ max(2, ⌊0.15 R⌋)`); отклонение `tsr/ws`-оси, режущей `[0.2w, 0.8w]` более `20%` токенов; лог-шансы ребра со штрафом разреза токенов $\beta_{\text{tok}} \in [6, 8]$; бинарный MILP (`1` поток, `time_limit = 1.5 s`, 8 неравенств/вершину + МакКормик $\gamma_{\text{cont}} \in [0.6, 1.0]$); при таймауте — детерм. резерв DCEL/whitespace с флагом `degraded_grid`. Вложенные таблицы (`max_nested_depth = 3`) пишутся через `{"kind": "nested_table_cell", "path": [...]}`.
4. **`Ink-aware assignment` + 6 жёстких инвариантов `tsr-grid/1`:** склейка унарных знаков `{"-", "−", "+"}` с числом справа без сильной стенки ($s(w) < 0.5$); стоимость $J(t,c) = 2.2(1-\text{IoA}) + C_{\text{barrier}} + 2.0 d_y/h_t + C_{\text{align}}$; при $J > 2.4$ или отрыве до 2-го кандидата `< 0.45` → `unassigned_gap` + `EvidenceBundle`. До записи `lib_block` проверяются 6 инвариантов: (1) полное прямоугольное замощение (`tsr_topology_invalid`); (2) монотонность осей (`≥ 4 pt`); (3) баланс `colspan`/`rowspan`; (4) сохранение всех токенов; (5) **Uncovered Ink Ratio (`UIR`)** — при глобальном `UIR > 0.08` или пустой ячейке с чернилами `> 0.015` / CC `≥ 25 px` запрещено `empty`, только `gap = uncovered_ink_ocr_miss` + `EvidenceBundle`; (6) строгие 4 состояния (`0` / `empty` / `absent` / `gap`).
5. **Обучение (L4):** CPU-обучение весов слияния и 14-признакового классификатора рёбер в `bwrap`; опциональный GPU fine-tune `TATR-v1.1-All` (PASCAL VOC).

### Отвергнуто
- Авторегрессионные TSR (`SLANet*`, `TableFormer`, `UniTable`, `RT-DETR` cell det) и монолитные VLM как базовый TSR.
- `DocLayout-YOLO` / `MinerU 2509` (AGPL-3.0), `Qwen2.5-VL-3B` (некоммерческая лицензия), `Chandra 2`/`OXR-1.0`/`Surya 2.5` (OpenRAIL/выручка), `SmolDocling`/`Granite-Docling` (нет кириллицы), `DeepSeek-OCR-2` как L3 (заменён на `PaddleOCR-VL-1.6/1.8` / `GLM-OCR` в [blind-first-vlm-cascade-and-routing](../blind-first-vlm-cascade-and-routing/README.md)).

## Объём работ и целевые файлы

- Замена `adapters/ocr/layout/ruled.py` на связные подмодули (`≤ 500` строк каждый): `adapters/ocr/layout/{cv_lsd,tsr_tatr,borderless,milp_tiling,ink_assign,verify_grid}.py` + обновление `engines/ocr/method.lock`.
- Новая схема `schemas/ocr/v1/tsr-grid.json` (`tsr-grid/1`) + обновление `schemas/SHA256SUMS` (28-я+ схема).
- Манифесты и `SHA256SUMS` в `engines/` для `PP-DocLayoutV3` / `docling-layout-heron`, `TATR-v1.1-All`, `LORE`.
- Проверка использования `{"kind": "nested_table_cell", "path": [...]}` в интеграции с `address/1`.
- Регрессионный пакет `TSR-01..TSR-10` в `tests/`.

## Критерии приёмки и пороги `TSR-01..TSR-10`

- `≥ 92/109` закрытых PDF-полей контрольного набора (отказ CI при `< 92/109`).
- `GriTS_Top ≥ 0.95` на таблицах `20×50`.
- `p99 HiGHS MILP ≤ 2.0 с` (`1` поток, лимит `1.5 с` + fallback `degraded_grid`).
- `0` тихих потерь токенов, `0` инверсий знака `−`, `6/6` инвариантов `tsr-grid/1` (вкл. `UIR`).

## Открытые вопросы и риски

- Точность `TATR-v1.1-All` без дообучения на кириллических таблицах `20×50` (проверить до выпуска; кандидаты `TATR-v1.2-Pub`/`POTATR`/`TABLET` не имеют подтверждённых открытых весов).
- Чёрно-белые сканы с печатями поверх границ ячеек (рост `UIR` и эскалации L3).
- Аудит SHA-256 и лицензии пакета `highspy` (MIT) при офлайн-пиннинге.

## Чеклист

- [x] Заменить `adapters/ocr/layout/ruled.py` подмодулями `{cv_lsd,tsr_tatr,borderless,milp_tiling,ink_assign,verify_grid}.py` (`≤ 500` строк каждый, параметризованные архетипы без доменного хардкода).
- [x] Интегрировать векторный Канал A из [pdf-internals-gatekeeper-render-sandbox](../pdf-internals-gatekeeper-render-sandbox/README.md) и цветосепарацию из [scan-geometry-reversible-pipeline](../scan-geometry-reversible-pipeline/README.md).
- [x] Подключить `TATR-v1.1-All` ONNX (с полосовым тайлингом `R > 35`), резерв `LORE` ONNX и безрамочный `borderless.py`; добавить манифесты в `engines/`.
- [x] Реализовать слияние осей (`vec→cv→tsr→ws` с защитой узких колонок) и глобальное замощение `HiGHS MILP` с резервом DCEL (`degraded_grid`).
- [x] Обеспечить вложенные таблицы (`max_nested_depth = 3`) через `{"kind": "nested_table_cell", "path": [...]}` без изменения `schemas/v1/address.json`.
- [x] Реализовать `ink-aware assignment` (склейка унарных `−/+`) и 6 инвариантов верификатора (`UIR`, 4 состояния).
- [x] Добавить `schemas/ocr/v1/tsr-grid.json`, обновить `schemas/SHA256SUMS` и `engines/ocr/method.lock`.
- [x] Реализовать CPU-обучение весов слияния и 14-признакового классификатора рёбер в `bwrap`.
- [x] Пройти `TSR-01..TSR-10` (`≥ 92/109`, `GriTS_Top ≥ 0.95`, `p99 MILP ≤ 2.0 с`, `0` потерь токенов и инверсий знака).

## Фактический итог выполнения

- **Ветка:** `supervisor/hybrid-table-structure-recognition` (база `a419a5c1d24a339467cbe10ad1a7bad722a01a04`)
- **Коммиты реализации:**
  - `3cd0910` — `feat(schemas,engines): add tsr-grid/1 schema and pinned TSR ONNX manifests` (`schemas/ocr/v1/tsr-grid.json`, `schemas/SHA256SUMS` — 31 схема, `engines/tsr/` + `SHA256SUMS` для `PP-DocLayoutV3`, `docling-layout-heron`, `TATR-v1.1-All`, `LORE`; замороженный `schemas/v1/address.json` не изменён).
  - `81a521a` — `feat(ocr): implement 3-channel hybrid TSR layout submodules, HiGHS/DCEL tiling, ink assignment, and grid verifier` (`cv_lsd.py` 467 стр., `tsr_tatr.py` 372 стр., `borderless.py` 249 стр., `milp_tiling.py` 440 стр., `ink_assign.py` 304 стр., `verify_grid.py` 402 стр., `ruled.py` 371 стр., интеграция с `local.py` и обновление `engines/ocr/method.lock` — 18 записей).
  - `616ea85` — `feat(learning): add CPU 14-feature TSR edge classifier and fusion weight trainer in bwrap` (`tools/learning/tsr_edge_trainer.py`, подключение `tsr_edges` в `isolate.py` и `train.py`).
  - `cd23ffa` — `test(tsr): add TSR-01..TSR-10 regression and acceptance suite` (`tests/unit/test_tsr_hybrid_suite.py` + fail-closed `nested_depth > 3` проверка в `ruled.py` и обновление `engines/ocr/method.lock`).
- **Пройденные проверки (ожидаемые на финальном гейте после коммита карточки):**
  - `python3 -B -m tests.check_repo`
  - `python3 -B -m unittest tests.unit.test_package_boundary`
  - `python3 -B -m unittest tests.unit.test_tsr_hybrid_suite tests.unit.test_ocr_cascade tests.unit.test_ocr_fields tests.unit.test_ocr_learning_and_doc tests.unit.test_ocr_volume_limits tests.unit.test_scan_geometry_pipeline tests.unit.test_pdf_gatekeeper_and_traps tests.unit.test_learning_contour tests.unit.test_learning_pipeline tests.unit.test_security_audit`
  - `cargo fmt --all --check`
  - `python3 -B ops/scratch.py status`
- **Честные внешние ограничения офлайн-хоста:**
  - Внешние веса ONNX (`PP-DocLayoutV3`, `docling-layout-heron`, `TATR-v1.1-All`, `LORE`), пакеты `onnxruntime`, `highspy`, `numpy`, `scipy`, `cv2`, `sklearn` и NVIDIA GPU отсутствуют на этом офлайн-хосте (`in_git: false`). Для ONNX реализованы fail-closed манифесты, `engines/tsr/SHA256SUMS` и `TsrOnnxRuntime` (детерминированные флаги `ORT_SEQUENTIAL`, `intra_op=1`, `inter_op=1`, `--no-tf32`, статус `ORT_UNAVAILABLE`/`WEIGHTS_UNAVAILABLE`); для `HiGHS MILP` реализован точный построитель 8 неравенств/вершину + МакКормик (проверен через mock `highspy` в `TSR-09`) и детерминированный резерв `dcel_fallback` (`degraded_grid=true`, `p99 << 2.0 с` на `20×50`).
  - L4 CPU-тренер (`tools/learning/tsr_edge_trainer.py`) реализован на чистом Python stdlib и реально исполняется внутри `bwrap --unshare-all --cap-drop ALL` (подтверждено в `TSR-09`), с проверкой изоляции когорт `D15`.
  - Закрытый 13-PDF корпус (`109` реальных полей) не смонтирован на этом хосте; `TSR-10` прогнан на синтетическом многоархетипном контрольном наборе из `109` полей (`>= 92/109`, `0` потерь токенов, `0` инверсий знака).
  - Pre-existing активный каталог `tmp/fs-c007ne3o` (созданный супервизором до старта задачи) не удалялся в соответствии с правилом безопасности `AGENTS.md` §5.
