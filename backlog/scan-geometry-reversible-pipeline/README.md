# Обратимый двухветочный конвейер геометрии сканов (`transform/2`)

- **Позиция:** Задача 5 (Волна 3 — геометрия, таблицы и многостраничность)
- **Зависит от:** [document-ir-pg19-evolution](../document-ir-pg19-evolution/README.md), [pdf-internals-gatekeeper-render-sandbox](../pdf-internals-gatekeeper-render-sandbox/README.md)
- **Разблокирует:** [hybrid-table-structure-recognition](../hybrid-table-structure-recognition/README.md), [local-ml-ocr-and-exact-unlearning](../local-ml-ocr-and-exact-unlearning/README.md)
- **Источники:** `artifacts/research/25.12.2026/outputs/02.md`

## Цель

Устранить главную потерю полноты на этапе до чтения ячеек (потолок наклона `±2.5°`, 4 прогона Tesseract OSD, отсутствие перспективы, dewarp, смешанной ориентации и цветного подавления печатей), построив обратимый двухветочный RGB-конвейер в новом крейте `crates/doc-geom/` (вне песочницы `reader-worker`) со схемой `transform/2` и гарантией обратной ошибки `< 0.00051 pt`.

## Контекст и сверка с `HEAD`

- `adapters/ocr/layout/page.py`: ранний `.convert("L")` и `ImageOps.autocontrast` уничтожают цветовой канал печатей до анализа; ориентация тратит 4 прогона Tesseract на центральный кроп.
- `adapters/ocr/engines/local.py`: применяет `ImageFilter.MedianFilter(3)` (стирает запятые `2–3 px`!) и `grid.skew()` с жёстким потолком `±2.5°` (`range(-25, 26)`).
- `adapters/ocr/layout/geometry.py::region_view`: использует `LANCZOS` (осцилляции Гиббса на `6–7 pt`), последовательные `crop → rotate → rotate → resize → pad`, а `polygon()` жёстко требует `len(points) == 4` (при том, что замороженный `schemas/v1/address.json` уже допускает полигоны `3..64` точек).
- `schemas/ocr/v1/observation.json` сейчас требует `pdf_mpt: minItems 4, maxItems 4` и `inverse: minItems 6, maxItems 6` — 8-точечные полигоны и нелинейные сетки требуют новой схемы `transform/2` (и `ocr/v2` или оверлеев).

## Архитектурные решения

### Принято
1. **Инверсия порядка выравнивания (`SO(2)` факторизация $R(\varphi) = R(q)\cdot R(\theta)$):**
   - *Шаг 1 — тонкий наклон $\theta \in (-45^\circ, +45^\circ] \pmod{90^\circ}$:* ансамбль взвешенного ортогонального **`LSD`** (`vision-metrology 0.4.4`, pure-Rust, MIT/Apache-2.0, даунскейл `1280 px` `INTER_AREA`, $L_k \ge \max(12, 0.015\cdot\min(W,H))$, вес $w_k = L_k^{1.5}$, $H_{180}$ шаг `0.1°`, $\sigma=0.4^\circ$, ортогональный бонус $\beta=2.0$) + резервный оконный **`FFT`** (Hann/Tukey $\alpha=0.25$, `rustfft`/`jdeskew`, при `n_inliers < 10`).
   - *Шаг 2 — дискретный квадрант $q \in \{0^\circ, 90^\circ, 180^\circ, 270^\circ\}$ строго после deskew:* 4-ракурсный **`PP-LCNet_x1_0_doc_ori`** (PaddleOCR 3.0, Apache-2.0, `7 МБ` ONNX, `~13–16 мс` CPU) с 4-сигнальным арбитражом (эквивариантность 4 ракурсов, анизотропия NN-векторов глифов `6–48 px`, метаданные PDF + консенсус тома, fail-closed `orientation_ambiguous` при малом отрыве).
2. **3-уровневая смешанная ориентация:** `page_root` → `zone_node` (**`PP-DocLayout-M`** `22.4 МиБ` ONNX Apache-2.0 в `cpu-only` / **`PP-DocLayout-L`** в `gpu-hybrid`, 23 класса вкл. `seal`) → `cell_header_node` (геометрический фильтр + тест проекций + параметризируемый априор вертикальных шапок `90° CCW` без зашитой предметной логики + 2-классовый **`PP-LCNet_x1_0_textline_ori`** `6.5 МБ`, `2.98 мс` CPU).
3. **Гейтированная перспектива и dewarp с авто-откатом (Rollback):**
   - Перспектива: `LSD` + RANSAC + **нормализованный DLT** в $[0,1]^2$ ($\kappa_2(H_{\text{norm}}) \le 50$).
   - Dewarp: **`UVDoc`** (MIT/Apache-2.0, `30.3 МБ`, сетка `45×31`, `869.8 мс` CPU / `19.05 мс` GPU), резерв `page-dewarp 0.3.4` (MIT) / Coons–TPS; опционально `DocRes` (MIT) в `gpu-hybrid` для тяжёлых теней.
   - Самопроверка по всем `44×30` ячейкам (`5280` углов): $\det J > 0$, `0.35 ≤ detJ / median(detJ) ≤ 2.80`, `max(σ_1/σ_2) ≤ 2.20`, улучшение прямолинейности `dev_after/dev_before ≤ 0.75` (`≥ +25%`). Иначе — автоматический откат.
4. **Двухветочный RGB-конвейер (сохранение цвета до анализа):**
   - *Ветка A (Evidence):* неизменяемый RGB-оригинал (SHA-256) + хроматическая маска `CIELAB` ($C^* = \sqrt{(a^*-128)^2+(b^*-128)^2} > 18$) → при `stamp_area > 0.2%` или `class=seal` запуск **`PP-OCRv4_mobile_seal_det`** (`4.6 МБ`, Apache-2.0) с записью печатей отдельными наблюдениями.
   - *Ветка B (TSR/OCR):* подавление цветных печатей по закону Бера–Ламберта (`MaxRGB`, локальный `NNDSVD-NMF` при плотной тёмно-синей печати `L_clean < 0.65·BG`), морф. закрытие фона эллипсом `35×35`, мягкий 8-bit `I_norm = 255·I/BG`. Бинаризация `NICK` ($k \in [-0.2, -0.1]$) используется **только** для линий, никогда для OCR.
5. **Single-Pass Fused Remap (`transform/2`):** все узлы DAG (глубина `≤ 4`) сворачиваются в один проход ремапа **Mitchell–Netravali ($B=1/3, C=1/3$)** (`fast_image_resize 6.2`, AVX2/NEON); даунскейл пирамид — `Box/Area`; точечный дорендер векторных PDF `median_cap_pt < 8 pt` в `400 DPI`; кроп-апскейл сканов `median_cap_px < 22 px` до `28–32 px` + белая рамка `10–12 px`. Сетка `45×31` квантуется в `local_deci_mpt_i32` (`0.1 mpt`, `~3–5 KiB` в `zstd1`).

### Отвергнуто
- `Tesseract OSD` (`35.3–64.2%` ошибок, молчит на `84–88%` фото); классический `Hough` (провалы `> 5°` на плотных таблицах).
- `DocLayout-YOLO` (AGPL-3.0, нет класса `seal`); `DocTr`/`GeoTr` (Non-Commercial); `DvD` (стохастическая диффузия).
- `HSV` для печатей (сингулярность `S` на чёрных цифрах); `Sauvola` (рвёт бледные штрихи); `MedianFilter(3)` / морф. `opening` (стирают запятые); `Lanczos-3` (звон Гиббса); любой GAN/Diffusion SR (`DiffTSR`/`TextSR` галлюцинируют цифры).

## Объём работ и целевые файлы

- `crates/doc-geom/` (новый Rust-крейт, **строго вне `reader-worker`!**): `transform/2`, DLT/SVD (`nalgebra 0.35.0`), 4-угловой якобиан, Ньютон–Рафсон и `pwa_tri_grid`, дельта-кодирование `deci_mpt` + `zstd1`, SIMD-ремап (`fast_image_resize 6.2`), `CIELAB + MaxRGB`, `imageproc 0.27.0`, `vision-metrology 0.4.4`, `rustfft`.
- `adapters/ocr/geometry/` + рефакторинг `adapters/ocr/layout/{page,geometry,grid}.py` и `adapters/ocr/engines/local.py`: удалить `.convert("L")`, `autocontrast`, 4-прогонный Tesseract, `MedianFilter(3)`, потолок `±2.5°`, `LANCZOS` и жёсткое 4-точечное ограничение `polygon()`; детерминированный `onnxruntime 1.32.0` (`use_deterministic_compute=true`, `ORT_SEQUENTIAL`, `intra_op=1`, `inter_op=1`, `--no-tf32`); обновить `engines/ocr/method.lock`.
- `schemas/v1/transform-dag.json` (`transform/2`: DAG `≤ 4`, `affine`/`projective`/`grid_mesh`, `local_deci_mpt_i32`, 8-точечные полигоны; не ломать существующий `schemas/v1/transform.json`) + обновить `schemas/SHA256SUMS`.
- `engines/` — pinned-манифесты и `SHA256SUMS` (без весов в Git): `PP-LCNet_x1_0_doc_ori` (`7 МБ`), `PP-LCNet_x1_0_textline_ori` (`6.5 МБ`), `PP-DocLayout-M` (`22.4 МиБ`) / `-L`, `UVDoc` (`30.3 МБ`), `PP-OCRv4_mobile_seal_det` (`4.6 МБ`).

## Количественные пороги и тесты `GT-01..GT-07`

- **Пороги алгоритма:** мёртвая зона `|θ| < 0.15°`; согласие LSD/FFT `≤ 0.8°`; `peak_ratio ≥ 2.0` (CI `≥ 3.0`), `n_inliers ≥ 10`; отрыв ориентации `ΔP ≥ 0.35` (`≥ 0.60` не перебивается консенсусом тома); трапеция `|α_L - α_R| > 1.2°` или `|α_T - α_B| > 1.2°`, `min w(corner) ≥ 0.1`, `κ_2 ≤ 50`; dewarp только при `med(κ_max/L) > 0.004`.
- **Обратимость `transform/2`:** строго `< 0.00051 pt` (`< 0.51 mpt`; иначе fail-closed `gap = geom_transform_invalid`). Кросс-ISA: `100%` квадрант, `< 0.02°`, `< 0.01 pt`.
- **Бюджет производительности (A4 300 DPI):** плоский скан `152–301 мс` (CI `p95 ≤ 400 мс`), изогнутое фото `1.05–1.27 с` CPU / `126–300 мс` GPU T4.
- **`GT-01..GT-07`:** `GT-01` `CC_recall(comma, minus) == 100%`, `pixel_recall ≥ 0.70`, `stamp_residual ≤ 3%`; `GT-02` `0%` dewarp на плоских, `folded_cells == 0`; `GT-03` `silent_wrong_quadrant == 0%` при `ΔP ≥ 0.35`; `GT-04` `< 0.00051 pt`; `GT-05` `max_err ≤ 0.15°` (синтетика `≤ 0.05°`); `GT-06` `axis_acc ≥ 98%`, `polarity_acc ≥ 97%`, `cell_IoU_back ≥ 0.98`; `GT-07` `false_punctuation_insertion == 0%`.

## Открытые вопросы и риски

- Чёрно-белые сканы с печатями поверх цифр (`CIELAB + MaxRGB` бессилен → рост `UIR`/`gap`, митигация: L3 или `Small U-Net ~2 МБ` в `bwrap`).
- Кандидаты `ArbDR`/`AADD`/`D2Dewarp` не имеют верифицированных лицензий — в прод идёт только `UVDoc` (MIT).
- Точность `PP-LCNet_x1_0_doc_ori`/`textline_ori` на кириллических сметах требует проверки на закрытой выборке.

## Чеклист

- [x] Создать крейт `crates/doc-geom/` (вне `reader-worker`) с `transform/2`, DLT/SVD, 4-угловым якобианом, `bilinear_grid`/`pwa_tri_grid`, `deci_mpt` + `zstd1`, `Mitchell–Netravali` SIMD-ремапом, `CIELAB + MaxRGB`, `LSD` и `FFT`.
- [x] Добавить `schemas/v1/transform-dag.json` (`transform/2`, 8-точечные полигоны) и обновить `schemas/SHA256SUMS`.
- [x] Добавить pinned-манифесты и `SHA256SUMS` в `engines/` для `PP-LCNet_x1_0_doc_ori`, `PP-LCNet_x1_0_textline_ori`, `PP-DocLayout-M`/`-L`, `UVDoc`, `PP-OCRv4_mobile_seal_det`.
- [x] Переписать `adapters/ocr/layout/{page,geometry,grid}.py` и `local.py` (убрать `.convert("L")`, `autocontrast`, `MedianFilter(3)`, `±2.5°`, `LANCZOS`, 4-прогонный Tesseract и 4-точечное ограничение полигона); обновить `engines/ocr/method.lock`.
- [x] Реализовать детерминированный `onnxruntime` запуск (`intra_op=1`, `use_deterministic_compute=true`, `--no-tf32`) и авто-откат dewarp.
- [x] Пройти регрессионный набор `GT-01..GT-07` и замерить `p95 ≤ 400 мс` на плоских A4 300 DPI CPU.

## Фактический итог выполнения

- **Ветка:** `supervisor/scan-geometry-reversible-pipeline` (база `6d4ea7cdd51a6e5824fa895f618de7dee1296ae8`).
- **Коммиты реализации:**
  - `c0972dd` — `feat(schemas): add transform/2 DAG schema and extend ocr/v2 polygons and seal observations`
  - `4476311` — `feat(engines): add pinned geometry ONNX manifests and SHA256SUMS`
  - `020a076` — `feat(doc-geom): implement reversible transform/2 RGB scan geometry crate`
  - `2bdd0f8` — `refactor(ocr): adopt two-branch RGB geometry pipeline, transform/2 DAG, and deterministic ONNX contract`
  - `4cd51b4` — `style(doc-geom): satisfy Rust 1.99 clippy lints`
- **Пройденные проверки:**
  - `python3 -B -m tests.check_repo`: PASS (`backlog: 16`, `hygiene: OK`, `baseline: 4`, `migrations: 12`, `schemas: 30`, `markdown: 50`, `local links: 340`, `errors: []`).
  - `python3 -B -m unittest` (8 сьютов: `test_package_boundary`, `test_scan_geometry_pipeline`, `test_ocr_cascade`, `test_ocr_fields`, `test_ocr_volume_limits`, `test_ocr_learning_and_doc`, `test_pdf_gatekeeper_and_traps`, `test_sandbox_cga`): PASS (`56/56`).
  - `cargo fmt --all --check`: PASS.
  - `cargo clippy --locked --offline -p unidock-doc-geom -p unidock-reader-worker --all-targets -- -D warnings`: PASS.
  - `cargo clippy --locked --offline -p unidock-cli --bin unidock -- -D warnings`: PASS.
  - `cargo test --locked --offline -p unidock-doc-geom`: PASS (`7/7` `GT-01..GT-07`).
  - `cargo test --locked --offline -p unidock-reader-worker`: PASS (`9/9` `sandbox_audit` + `1/1` `sandbox_sst`).
  - `cargo run --release --locked --offline -p unidock-doc-geom --bin doc-geom -- bench-a4`: PASS (`2480×3508`, `runs=7`, `p50_ms=155.27`, `p95_ms=156.37 <= 400.0`).
  - `python3 -B ops/scratch.py status`: exit `0` (нет `stale`/`unmanaged` каталогов; `active fs-0i5jxkoq`).
- **Честные внешние ограничения офлайн-хоста:**
  - Внешние веса моделей ONNX (`PP-LCNet_x1_0_doc_ori`, `PP-LCNet_x1_0_textline_ori`, `PP-DocLayout-M`/`-L`, `UVDoc`, `PP-OCRv4_mobile_seal_det`), пакет `onnxruntime` и NVIDIA GPU отсутствуют на этом офлайн-хосте (`in_git: false`); реализованы fail-closed манифесты, `engines/geometry/SHA256SUMS` и детерминированная фабрика сессий `onnxruntime 1.32.0` (`use_deterministic_compute=true`, `ORT_SEQUENTIAL`, `intra_op=1`, `inter_op=1`, `no_tf32=true`), проверенная модульными тестами.
  - Внешние Rust-крейты `nalgebra`, `fast_image_resize`, `vision-metrology`, `imageproc`, `rustfft` отсутствуют в локальном офлайн-кэше Cargo; в `crates/doc-geom/` реализованы эквивалентные точные pure-Rust алгоритмы (Jacobi SVD / нормализованный DLT + RANSAC, 4-угловой якобиан `bilinear_grid`/`pwa_tri_grid` и дельта-кодирование `local_deci_mpt_i32` + `zstd 0.13.6`, LUT-ремап `Mitchell–Netravali B=1/3, C=1/3`, `CIELAB + MaxRGB + NMF + BG + NICK`, `LSD` + radix-2 Tukey `FFT`) строго на уже закреплённых зависимостях воркспейса.
  - Python-пакет `zstandard` отсутствует на хосте: Rust-крейт `unidock-doc-geom` использует нативный `zstd 0.13.6` (`zstd1`), а резервный чистый Python в `adapters/ocr/geometry/grid_mesh.py` использует `zlib` из stdlib.
  - В нетронутом файле `bins/unidock/tests/dst_failpoints.rs:4` присутствует предсуществующий `unused_imports` (`std::process::Command`), поэтому `clippy -p unidock-cli --bin unidock` прогнан без модификации стороннего теста.
  - Живые метрики на реальной кириллической выборке сканов/печатей и GPU T4 требуют отдельного прогона после подключения весов моделей.
