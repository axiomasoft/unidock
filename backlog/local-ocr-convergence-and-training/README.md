# Схождение локального OCR/TSR, чистая архитектура и первичное обучение (`local-ocr-convergence-and-training`)

- **Позиция:** Задача 19 (Сессия 1 — доводка ядра и локального ML-контура)
- **Зависит от:** — (локальное CPU-окружение `target/learning/env` устанавливается через `./engines/learning/setup_cpu_env.sh` и проверяется `python3 -B -m ops.doctor`)
- **Разблокирует:** `hard-case-mining-and-local-model-training` (Задача 20)
- **Связанная документация:** [Контуры обучения](../../docs/internals/learning-pipeline.md) · [5-уровневый каскад](../../docs/architecture/cascade-schemes.md) · [Карта команд](../../docs/reference/commands.md) · [Установка](../../docs/getting-started/installation.md)

## Цель

Упростить архитектуру модулей на границе `<= 500` строк, довести локальный CPU-конвейер OCR/TSR близко к 100% на текущих 71 документах (66 семейств валидации, без доменного хардкода) и обучить первичные базовые модели Контура A (`tsr_edges` + `MultiTaskCellCriticV2` на 5 000+ синтетике), чтобы внешний агент требовался только для минимального спорного хвоста (`< 5%` ячеек).

## Контекст (отправная точка после Iteration 4, `HEAD = e4df924`)

- **Аудит корпуса (`target/reports/corpus-synthesis-audit.json`):** `58/71 pass` (**57/57** нативных документов `missing=0, crit=0, topo=0`, **1/1** `NEG-JPG-PHOTO-001` `extra=0, IoU=1.000`).
- **Агрегат по 13 PDF (Stage 1 → Iter 4):** `matched: 0 → 13`, `missing: 149 → 123`, `extra: 1027 → 56 (-94.5%)`, `mean_iou: 0.424 → 0.702`, `gaps: 46 → 9 (-80.4%)`.
- **Подтверждённые точки роста (по отчётам `Gemini Neon (High)` в `target/reports/visual-critic/iter4/`):**
  - `NEG-PDF-VOLUME-001`: точная топология `10×6 (55)`, `TEDS=1.0`, `topo=0`, `IoU=0.994`, но 16 точечных ошибок сырого Tesseract (`м²→м?`, `м³→3\nМ`, `16,16→6-е`);
  - `EST-PDF-SCAN-003`: мега-склейки и галлюцинации (`ООН`/`ОЛЕНЯ`/`ПОНИ`/`КОНЯ`) = `0`, `p13` `34/34` итогов точны, но остаётся проступание правой вертикали (`5 780,561`, `-8 544,631`, 23+ хвоста `|`/`]`/`);
  - `EST-PDF-SSR-001/002`: все суммы точны, но ~0.8° наклон/слабый контраст прячут внутренние вертикали (`14×1`, `34×3`); `SSR-001 p2` и `SSR-003 p2` — пропущены 2-строчные таблицы-продолжения;
  - `NEG-PDF-JOURNAL-001`: `"гофра-трубе"` `28/45`, все `101/101` длин и `3/3` итогов точны, но избыточная нарезка строк/колонок (`p1:76×8`, `p4:45×11`);
  - `NEG-PDF-DRAWING-001`: CAD-план всё ещё даёт ложную таблицу `8×15`; `EST-PDF-SCAN-003 p1`: неповёрнутая обложка, `p13`: короткие вертикали шапки;
  - монохромные круглые печати и рукописные синие подписи; разреженные `MIX-PDF-001 p1`, `CONT-PDF-001 p1`, `DRAW-PDF-001 p1` (`gap:orientation_ambiguous` на 7 симметричных глифах);
  - остаточные дефекты `silver`-слепков для ручной доводки: `EST-PDF-SSR-002 p1:b10` (40 пустых слотов), `DRAW-PDF-001 p1:b1..b4` (VLM-проза и разбиение строки).
- **Инфраструктура:** 28 ядер CPU; изолированный CPU ML/TSR рантайм в `target/learning/env` (вне Git) с `numpy`, `scipy`, `onnxruntime`, `highspy`, `lightgbm`, `openvino`, `torch` (`+cpu`), `rapidocr-onnxruntime`, `augraphy`, `albumentations`, `jsonschema`; диагностика через `python3 -B -m ops.doctor`.

## Объём работ

1. **Этап A — Чистая архитектура и ускорение цикла:**
   - Декомпозировать перегруженные модули (`cv_lsd.py` `499`, `registry.py` `499`, `page.py` `488`, `snapshot_visual_blocks.py` `482`, `critic_v2.py` `481`, `milp_tiling.py` `456`, `local.py` `454`) на связные подмодули `<= 380` строк с обновлением `engines/ocr/method.lock`.
   - Запускать `solve_rectangular_tiling` через реальный `highspy` (из `target/learning/env`), замерив дельту против `dcel_fallback` на 13 PDF.
   - Ускорить пересборку аудит-пака до 8–12 параллельных воркеров (на 28 ядрах CPU целевое время `<= 2.5 мин`).
2. **Этап B — Итерация 5 (ячейки, числа и разреженные страницы):**
   - Морфологическое снятие собственных боковых/верхних/нижних границ ячейки перед OCR (устранить `|`/`]`/`)` и ложную `1` справа на `SCAN-003`).
   - Апскейл + однострочный числовой retry для узких колонок, запятых и надстрочных (`1,15→115`, `м²`, `м³`, `Ø20`).
   - Поправить `psm=6`/`psm=11` на разреженных страницах (`MIX-PDF-001 p1`, `CONT-PDF-001 p1`) и добавить `0°`-приор для малого числа симметричных глифов (`DRAW-PDF-001 p1`).
3. **Этап C — Итерация 6 (геометрия таблиц, повороты, печати):**
   - Локально-наклонный зонд вертикалей под остаточный наклон `0.3–1.0°` (`SSR-001`, `SSR-002`).
   - Разрешить 2-строчные таблицы-продолжения (`SSR-001 p2`, `SSR-003 p2`) и сохранить короткие вертикали шапок (`SCAN-003 p13`).
   - Подавить ложную нарезку строк/колонок (`JOURNAL-001`, `DRAWING-001/002`), разделить составные таблицы через белый зазор (`SCAN-003 p6`), отсечь CAD-планы (`DRAWING-001 p1`).
   - Нормализовать 90°-ориентацию нетабличных страниц (`SCAN-003 p1`, `p13`) и добавить геометрический детектор монохромных круглых печатей (поверх CIELAB).
   - Устранить подтверждённые мелкие дефекты `silver`-слепков (`EST-PDF-SSR-002 p1:b10`, `DRAW-PDF-001 p1:b1..b4`).
4. **Этап D — Локальный ONNX/ML-стек и первичное обучение (Контур A CPU `bwrap`):**
   - Подключить локальный `PP-OCRv6`/`eslav_PP-OCRv5` ONNX (и при наличии весов `PP-DocLayoutV3`/`TATR`) через `target/learning/env` с сохранением `tesseract-best` как фиксированного фолбэка.
   - Обучить базовый 14-признаковый классификатор рёбер `tsr_edges` (`tools/learning/tsr_edge_trainer.py`) и базовый `MultiTaskCellCriticV2` (`tools/learning/train.py`) строго на `synthetic` (5 000+ кропов в `target/learning/synthetic`, без утечки 66 валидационных семейств).
   - Откалибровать `HybridCascadeExecutor`, проверить долю эскалаций к внешнему агенту в `benchmarks/ocr/matrix.py --allow-silver-preview` и провести независимую проверку `Gemini Neon (High)`.

## Критерии приёмки

- Все затронутые `.py`-файлы в ядре `<= 400` строк; `engines/ocr/method.lock` и `SHA256SUMS` валидны.
- `python3 -B -m ops.doctor` и `python3 -B -m tools.learning check-env` возвращают `ok: true` (`highspy` MILP активен).
- На 13 PDF заметное снижение `crit`, `topo`, `missing`, `extra` и доли спорного хвоста относительно Iter 4 (`target/reports/corpus-synthesis-audit.json` обновлён и подтверждён `Gemini Neon (High)`).
- Все машинные слепки остаются строго `status: "silver"` (`human_verified: false`); ни одно из 66 семейств `corpus/snapshots/` не попало в обучение.
- `./tests/verify.sh`, `python3 -B -m tests.check_repo`, профильные unit-тесты и `python3 -B ops/scratch.py status` (`clean`) зелёные.

## Чеклист

- [ ] Декомпозировать `cv_lsd.py`, `registry.py`, `page.py`, `snapshot_visual_blocks.py`, `critic_v2.py`, `milp_tiling.py`, `local.py` до `<= 380` строк и обновить `engines/ocr/method.lock`.
- [ ] Прогнать аудит 13 PDF с реальным `highspy` (8–12 воркеров) и зафиксировать дельту относительно `dcel_fallback`.
- [ ] Итерация 5: снять боковые рамки ячеек перед OCR, добавить апскейл/числовой retry, поправить `MIX`/`CONT`/`DRAW` и прогнать `Gemini Neon (High)`.
- [ ] Итерация 6: наклонный зонд вертикалей, 2-строчные таблицы, анти-дробление строк, разрыв `SCAN-003 p6`, CAD-фильтр, 90°-обложка `p1`/`p13`, монохромные печати и остаточные `silver`-правки.
- [ ] Подключить `PP-OCRv6`/`eslav_PP-OCRv5` ONNX (с фиксированным фолбэком `tesseract-best`) и замерить прирост на `JOURNAL-001`, `VOLUME-001`, `SCAN-003`.
- [ ] Обучить первичные `tsr_edges` и `MultiTaskCellCriticV2` в Контуре A CPU `bwrap` (побитовый SHA-256) строго на `synthetic` и откалибровать пороги `HybridCascadeExecutor`.
- [ ] Обновить `target/reports/corpus-synthesis-audit.json` и `target/reports/ocr-matrix.{json,md}` (`--allow-silver-preview`, сохранив `--gold-only` fail-closed).
- [ ] Прогнать `./tests/verify.sh`, `python3 -B -m tests.check_repo`, `python3 -B -m ops.doctor`, `python3 -B ops/scratch.py status` (`clean`).
