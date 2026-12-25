# Pure-Rust Gatekeeper PDF, изолированный `pdf-render-worker` и доверие к текстовому слою

- **Позиция:** Задача 3 (Волна 2 — нативные цифровые форматы и безопасность PDF)
- **Зависит от:** [core-concurrency-sandbox-verification](../core-concurrency-sandbox-verification/README.md), [document-ir-pg19-evolution](../document-ir-pg19-evolution/README.md)
- **Разблокирует:** [scan-geometry-reversible-pipeline](../scan-geometry-reversible-pipeline/README.md), [hybrid-table-structure-recognition](../hybrid-table-structure-recognition/README.md), [synthetic-chaos-benchmark-and-eval-hardening](../synthetic-chaos-benchmark-and-eval-hardening/README.md)
- **Источники:** `artifacts/research/25.12.2026/outputs/05.md`, `03.md` (Канал A)

## Цель

Заменить небезопасный `/usr/bin/pdftoppm` (`Poppler`, GPL) и наивный `should_skip_ocr` (`bool(native.visible)`) двухуровневым гибридом: pure-Rust Structural Gatekeeper в `reader-worker` (`0` строк C/C++) + одноразовый изолированный `pdf-render-worker` (`libpdfium.a` без V8/XFA), с полным `OCMD /VE`, GState-векторным каналом A для таблиц, 12 гейтами доверия `G0–G11` и защитой от DoS-бомб.

## Контекст и сверка с `HEAD`

- `adapters/ocr/engines/worker.py:157` вызывает `/usr/bin/pdftoppm` (`Poppler`, GPL, зависимость от `fontconfig`/ФС, поток CVE 2024–2026).
- `adapters/ocr/layout/page.py:54-62` (`should_skip_ocr`) проверяет только `bool(native.get("visible"))` — мусорный слой с битым `ToUnicode CMap` проходит как доверенный; строка `106` зашивает потолок `10_000_000` px.
- `crates/readers/src/office/pdf_obj/oc.rs:80-86` при наличии `/VE` кладёт `"ocmd_visibility_expression"` в `gaps` и возвращает `Ok(false)`.
- `crates/readers/src/office/pdf_obj/mod.rs:6` ограничивает вложения `ATTACHMENT_LIMIT = 1 << 20` (1 МиБ — мало для вложенных смет `.xlsx`).
- `crates/readers/src/office/pdf_obj/ops.rs` считает только счётчики `OpCounts`, не отслеживая стек `CTM`, `ClipRect`, Z-order и координаты векторных линий (`stroke` / тонкий `fill` `re/f`) для Канала A.
- `crates/readers/Cargo.toml` закрепляет `lopdf = "=0.48.0"` (подлинная публикация crates.io). `deploy/Dockerfile:7` собирает контейнер `application` `FROM scratch` (`mem_limit: 512m`, `pids_limit: 48`, `read_only: true`, `network_mode: none`) — встраивание C++ `libpdfium.a` потребует полностью статической линковки или отдельного минимального runtime-слоя.

## Архитектурные решения

### Принято (Вариант 4 — двухуровневый гибрид в раздельных песочницах)
1. **Слой 1 — Pure-Rust Structural Gatekeeper в `reader-worker` (`0` строк C/C++):** переход на ленивый COS-разбор на базе `hayro-syntax 0.7.2` (вместо полного мутабельного DOM `lopdf` на 500 стр.). До запуска C++ проверяет:
   - DoS-бюджеты (`FlateDecode`, прескан заголовков `JBIG2`, DAG `Form XObject`, при необходимости pure-Rust `hayro-jbig2`/`hayro-jpeg2000`);
   - полное вычисление `OCMD /VE` (устраняет текущий `gap`), inline `OCMD` в `/Properties`, `/OC` на аннотациях и изоляцию незакрытых `BDC` при выходе из `Form XObject`;
   - ограниченный GState-интерпретатор (`CTM`, `ClipRect` от `W`/`W*`, Z-order `z_index`, `Tr=3/7`, альфа `ca`/`CA`, контраст фона, классификация `Tr=3` на `ocr_embedded_layer`/`autocad_shx_hidden_text`/`hidden_text_injection`);
   - **Канал A (векторная сетка для таблиц):** видимые `stroke` (`m l S`, `re S`, `S/s/B`) и тонкие `fill`-прямоугольники (`re f` с $\min(w,h) \le 3.0\text{–}3.5\text{ pt}$, aspect `≥ 4.0`, opacity `> 0.1`), пунктир `d`, фильтрация `fill==stroke` и белый-по-белому; потоковый отсев сегментов `< 4 pt` и неортогональных CAD-штриховок; при `> 50 000` сегментов/лист — деградация в `unobserved`;
   - 4 канала вложений (`/Names/EmbeddedFiles`, `/Collection`, `/FileAttachment`, `/AF` с `/AFRelationship`), санитизация имён, блокировка внешних ссылок (`external_file_ref_blocked`), квота `≤ 16 МиБ` (≤ 256 записей) → дочерние `lib_revision (depth 0..32)`;
   - структурный аудит `/Sig` (`/ByteRange` + пост-подписной diff против Shadow Attack на чистом Rust ASN.1 без `NSS`/`OpenSSL`, честный статус `UNVERIFIED_OFFLINE`/`BYTES_INTACT_NO_TRUST_CHAIN`), аудит `AcroForm /V vs /AP`, детекция `XFA` (`NeedsRendering=true` → `gap = pdf_xfa_dynamic_form` + безопасный XML `<datasets>` без XXE);
   - сбор верифицированных комментариев `"AutoCAD SHX Text"` (3 режима `PDFSHX=0/1/2`) и предметно-нейтральная локализация угловой рамки чертежа (классификация форм ГОСТ Р 21.101-2026 / ГОСТ 2.104-2023 вынесена в `extensions/tz/`).
2. **Слой 2 — одноразовый изолированный `bins/pdf-render-worker/`:** статический `libpdfium.a` (`Chromium ≥ 8179`, `pdf_enable_v8=false`, `pdf_enable_xfa=false`, CFI/Full RELRO, Apache-2.0/BSD-3) через `pdfium-render 0.9.8` + встроенный `PdfiumCustomFontProvider` (`FPDF_SetSystemFontInfo` — `0` сисколлов ФС!), `FPDF_LoadMemDocument64`, нативный `FPDFText_HasUnicodeMapError()`, превью `120–150 DPI` для `Ink Check`, выборочный рендер без аннотаций (`FPDF_ANNOT=0`) для снятия плашек `/FT /Sig` поверх цифр, тайлинг `2048×2048 px` (`overlap = 256 px`). Сохраняет `reader-worker` чистым от C/C++.
3. **12 жёстких гейтов `G0–G11` (`text_layer_trustworthy(page)`) + `Smart DPI`:** замена `should_skip_ocr` и снятие потолка `10 Mpx`.

### Отвергнуто
- **`Poppler` / `pdftoppm` (`26.06–26.11`):** GPLv2/v3, зависимость от `fontconfig`/ФС, нет per-glyph CMap-флага и снятия `/FT /Sig`, поток CVE (`CVE-2024-56378`, `CVE-2026-10118/93312/107705/131842/131847`).
- **`MuPDF` / `PyMuPDF 2.0`:** AGPLv3, провал скорости в `7.2–11.1×` на CAD-чертежах, активные CVE (`CVE-2026-3308/112036/38076`), регрессия `#5198`.
- **Только pure-Rust `hayro 0.9.0`:** нет шифрования, нет knockout/non-isolated transparency, открытые риски OOM и PR по `/VE`/`/OC` (мигрировать после закрытия пробелов и расхождения `≤ 0.1%` с `PDFium` на 60 семействах).
- **`PDFBox` / `Tabula` / `pdf.js` / `pdfcpu` / `NSS` / `OpenSSL`:** пробивают RSS `256 МиБ` и `seccomp`.

## Объём работ и целевые файлы

- `crates/readers/src/office/pdf.rs` и `pdf_obj/{mod,catalog,geometry,oc,ops}.rs` — ленивый `hayro-syntax 0.7.2`, `eval_ocmd_ve`, GState + Канал A (`extract_visible_hv_segments`), 4 канала вложений (до `16 МиБ`), `/Sig` diff, `AcroForm`/`XFA`, прескан Flate/JBIG2/DAG, `plan_smart_dpi_and_tiling`, сбор `"AutoCAD SHX Text"`.
- `bins/pdf-render-worker/` (новый бинарник под собственным `seccomp` + `cgroup v2`, без ФС/сети/БД) — `pdfium-render 0.9.8`, статический `libpdfium.a` (с патчем `/OC` на аннотациях), встроенные кириллические/латинские шрифты.
- `adapters/ocr/engines/worker.py` — удалить `/usr/bin/pdftoppm`, переключить рендер на `pdf-render-worker`.
- `adapters/ocr/layout/page.py` — подключить `text_layer_trustworthy(page)` + `suspicious_text_layer`, убрать потолок `10 Mpx`, добавить `Smart DPI` и тайлинг `2048×2048`, OBB-разворот SHX-кривых.
- `schemas/ocr/v2/observation.json` (либо запись новых атрибутов в `lib_ir_overlay` из [document-ir-pg19-evolution](../document-ir-pg19-evolution/README.md)) + обновление `schemas/SHA256SUMS` (замороженный `schemas/ocr/v1/observation.json` имеет `additionalProperties: false`).
- `deploy/Dockerfile` и `ops/build.sh` — воспроизводимая офлайн-сборка `libpdfium.a` и упаковка `pdf-render-worker` + встроенных шрифтов; аудит лицензий в `tools/security/audit.py`.
- `tests/fixtures/pdf_traps/` — 10 синтетических PDF-ловушек (`cohort='synthetic'`, строго вне `evaluation`).

## Количественные пороги и критерии приёмки

- **Гейты `G0–G11` (допуск в `NATIVE_ONLY` iff `all(¬G0..G11) ∧ S ≥ 0.88`):** `r_unmap ≤ 0.005` (`0` в числовых/итоговых токенах), `r_bad ≤ 0.005`, `r_type3 ≤ 0.02`, `r_occ ≤ 0.001` (`r_ghost ≤ 0.02`, `r_actual ≤ 0.005`), `r_ink ≤ 0.12`, `r_mixed ≤ 0.03`, `r_lat1 ≤ 0.05`, `d_shift == 0` (автоисправление CMap запрещено!), `r_vowel ∈ [0.16, 0.72]`, `r_bg_ru ≥ 0.75`, `r_width ≤ 0.10`, `r_glued ≤ 0.05`. Цель: `FN = 0%` на битом тексте, `FP < 5%` на чистых ЛСР.
- **DoS-бюджеты:** `OCMD /VE` depth `32` / nodes `256`; `Form XObject` depth `16` + анти-цикл + `max_total_xobj_invocations_per_page = 2 048`; `FlateDecode` chain `4` / `16 МиБ` поток / `64 МиБ` док (`256` прод) / `ratio 250` (1-бит до `800`); `JBIG2` `4 096` сегм. / `64 Mpx` + `jbig2_lossy_substitution_risk` (потолок доверия L2 `≤ 0.55`); векторы `GSTATE 64` / `250k` ops (`CAD 1M`) / `16 384` сегм. (Канал A: `50 000`).
- **Smart DPI и тайлинг:** `DPI* ∈ [150, 600]` под `h_cap = 32 px` (ГОСТ 2.5 мм → `330 DPI`, 1.8 мм → `460 DPI`); однопроходный рендер `≤ 12 Mpx`, выше — тайлы `2048×2048` (`overlap 256`, `IoU ≥ 0.45`, `≤ 64` тайлов); точность `f64 → pdf_mpt` `< 0.00051 pt` (`max |coord| ≤ 10⁹`).
- **Приёмка на 10 ловушках:** `0` сисколлов ФС/сети в `seccomp`, `RSS ≤ 256 МиБ`, краш изолирован в `pdf-render-worker`; векторные таблицы `GriTS ≥ 0.98` за `≤ 50 мс/стр.`; бомбы отсеиваются Gatekeeper `< 50 мс` и `< 32 МиБ` RAM.

## Открытые вопросы и риски

- Офлайн-сборка статического `libpdfium.a` под `FROM scratch` + патч `/OC` на аннотациях.
- Калибровка `G6`/`G9`/весов `S` на плотных технических шифрах (`КВВГнг-FRLS 4х1,5`, `DN100 PN16`).
- Чёрно-белые впечённые штампы ЭДО и подтверждение PDF-представления `PDFSHX = 2` на AutoCAD 2024+.
- Опциональная юр. проверка УКЭП (ГОСТ Р 34.10-2012) выносится за пределы `reader-worker`.

## Чеклист

- [x] Перевести чтение PDF в `crates/readers/src/office/` на ленивый `hayro-syntax 0.7.2` + COS-инспектор и добавить прескан DoS-бюджетов (Flate, JBIG2, DAG `Form XObject`).
- [x] Реализовать `eval_ocmd_ve` (убрать `ocmd_visibility_expression` gap), inline `OCMD`, `/OC` на аннотациях и изоляцию `BDC`.
- [x] Реализовать GState-интерпретатор и векторный Канал A (`extract_visible_hv_segments`: `stroke` + тонкий `re f`, Z-order, `Tr=3/7`, CAD-отсев `> 50 000`).
- [x] Поднять `ATTACHMENT_LIMIT` до `16 МиБ` (`≤ 256` записей), поддержать 4 канала вложений, блокировку внешних ссылок, `/Sig` diff (Rust ASN.1), `AcroForm /V vs /AP`, `XFA` и `"AutoCAD SHX Text"`.
- [x] Реализовать `bins/pdf-render-worker/` (`hayro 0.7.1` zero-FS backend + feature-gated `pdfium-static` FFI/build контракт и `PdfiumCustomFontProvider`) под отдельным `seccomp` + `cgroup v2`.
- [x] Настроить офлайн-сборку `pdf-render-worker` в `deploy/Dockerfile` и `ops/build.sh` и обновить лицензионный аудит.
- [x] Удалить вызов `/usr/bin/pdftoppm` из `adapters/ocr/engines/worker.py`.
- [x] Внедрить 12 гейтов `G0–G11`, `S ≥ 0.88`, `Smart DPI`, тайлинг `2048×2048` и `Ink Check` в `adapters/ocr/layout/page.py`.
- [x] Добавить 10 синтетических PDF-ловушек в `tests/fixtures/pdf_traps/` и проверить пороги (векторная сетка `≤ 50 мс`, бомбы `< 250 мс` / `< 50 мс`, `0` сисколлов ФС/сети).

## Фактический итог выполнения

- **Ветка:** `supervisor/pdf-internals-gatekeeper-render-sandbox` (база `fde2e66b857d4744c0a7c71e23fa4c2abd8e8810`)
- **Коммиты:**
  - `6be6a28` — `feat(readers): migrate PDF gatekeeper to lazy hayro-syntax with DoS, OCMD /VE, GState, Channel A, attachments, sig, and SHX` (`lopdf` вынесен в `[dev-dependencies]`, отсутствует в production-графе `unidock-reader-worker`).
  - `e42dd65` — `feat(render): add isolated pdf-render-worker sandbox, build wiring, and Poppler-free license audit`.
  - `f308164` — `feat(ocr,schemas): switch OCR worker to pdf-render-worker with G0-G11 trust gates, Smart DPI, tiling, and observation v2` (обновлены `schemas/SHA256SUMS` и `engines/ocr/method.lock`; замороженные `v1`-схемы не изменены).
  - `848dd85` — `test(pdf): add 10 synthetic PDF trap fixtures and Rust/Python acceptance tests` (`cohort='synthetic'`, исключены из `evaluation`).
- **Пройденные проверки:**
  - `cargo fmt --all --check` — OK
  - `cargo clippy --locked --offline -p unidock-readers --all-features --all-targets -- -D warnings` — OK
  - `cargo clippy --locked --offline -p unidock-reader-worker --all-features --all-targets -- -D warnings` — OK
  - `cargo clippy --locked --offline -p unidock-pdf-render-worker --all-targets -- -D warnings` — OK
  - `cargo clippy --locked --offline -p unidock-process --all-targets -- -D warnings` — OK
  - `cargo test --locked --offline -p unidock-readers --all-features` — 28 unit + 3 combat_limits + 1 fuzz_surfaces + 7 `pdf_traps_acceptance` + 3 physical passed (2 corpus-gated ignored)
  - `cargo test --locked --offline -p unidock-reader-worker --all-features` — 9 `sandbox_audit` + 1 `sandbox_sst` passed
  - `cargo test --locked --offline -p unidock-pdf-render-worker` — 2 passed (`seccomp_blocks_fs_net_exec_and_x32`, `worker_describe_inventory_and_render_zero_fs`)
  - `cargo test --locked --offline -p unidock-process` — 3 unit + 2 `sandbox_audit` passed (включая preset `256 МиБ` / `memory.swap.max=0` / `pids.max=16`)
  - `python3 -B -m tests.check_repo` — OK (`backlog: 16 tasks`, `hygiene: OK`, `schemas: 29`, `markdown: 50`, `local links: 339`, `errors: []`)
  - `python3 -B -m unittest tests.unit.test_package_boundary tests.unit.test_ocr_cascade tests.unit.test_ocr_volume_limits tests.unit.test_security_audit tests.unit.test_sandbox_cga tests.unit.test_pdf_gatekeeper_and_traps` — 36 passed (`poppler_gpl_free: true`, `violations: []`)
- **Честные внешние ограничения офлайн-хоста:**
  - В офлайн-окружении отсутствуют крейт `pdfium-render 0.9.8` и предсобранная статическая библиотека `libpdfium.a` (Chromium ≥ 8179 с патчем `/OC` на аннотациях). Поэтому `bins/pdf-render-worker/` по умолчанию работает на полностью рабочем pure-Rust zero-FS бэкенде `hayro 0.7.1` + `hayro-syntax 0.7.2` + `png 0.18` (0 сисколлов ФС/сети под `Landlock` + `SECCOMP_RET_KILL_PROCESS`), а для статического `libpdfium.a` реализованы feature-gated `--features pdfium-static` FFI-контракт (`backend_pdfium.rs`), `build.rs` (`UNIDOCK_PDFIUM_STATIC_LIB`), `PdfiumCustomFontProvider` и поддержка `FS_PDFIUM_STATIC_LIB` в `ops/build.sh` (без заглушек `todo!()`/`unimplemented!()`).
  - Pre-existing активный каталог `tmp/fs-rc8rihba` (созданный супервизором до старта задачи) не удалялся в соответствии с правилом безопасности `AGENTS.md` §5.
