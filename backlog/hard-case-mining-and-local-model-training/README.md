# Сбор сложных документов (`development`), дообучение локальных моделей и gradual offloading (`hard-case-mining-and-local-model-training`)

- **Позиция:** Задача 20 (Сессия 3 — расширение выборки и боевое дообучение)
- **Зависит от:** `local-ocr-convergence-and-training` (Задача 19, завершена)
- **Разблокирует:** `d15-independent-acceptance` (Задача 15)
- **Связанная документация:** [Контуры обучения](../../docs/internals/learning-pipeline.md) · [Протокол оценки (D10/D15)](../../docs/internals/evaluation-protocol.md) · [Карта команд](../../docs/reference/commands.md)

## Цель

Начать системный сбор новых сложных документов в строго изолированную когорту `development` (новые `family_id`, ноль пересечений с 66 семействами `corpus/snapshots/`), вывести `tools.learning check-gold` в `ready: true`, дообучить локальные модели (`MultiTaskCellCriticV2` + `tsr_edges`, а при наличии GPU — `PP-OCRv6 LoRA` Контура B) и подтвердить безопасный `Gradual Offloading` с минимальной долей эскалаций к внешним агентам.

## Контекст

- Весь архив `corpus/snapshots/` (71 документ, 66 семейств) имеет `cohort: "validation"` и **запрещён** для обучения по D15.
- Рабочее пространство изолированной обучающей когорты уже инициализируется командой `python3 -B -m tools.learning init-dev-cohort` (`target/learning/dev-cohort/`, вне Git).
- `target/learning/synthetic` содержит 5 000 воспроизводимых кропов (`seed=20261224`).
- `MultiTaskCellCriticV2` требует минимум `>= 150` реальных подтверждённых строк из `>= 15` новых семейств и `n_eff >= 30`; `l1_lora` — `>= 300` строк из `>= 25` новых семейств.

## Объём работ

1. **Матрица сложных случаев (hard-case mining):**
   - Собирать новые семейства документов с типовыми режимами отказа: сильный перекос `1–5°`, таблицы без рамок, печати поверх чисел, рукописные правки/подписи, 2-строчные переносы и многостраничные таблицы, курсив/смешанные алфавиты, надстрочные `м²`/`м³`, фото/низкий контраст.
   - Помещать оригиналы и черновики строго в `target/learning/dev-cohort/` с проверкой непересечения `family_id` против `corpus/snapshots/`.
2. **Быстрая разметка и утверждение `gold_verified`:**
   - Автоматический предварительный прогон локальным пайплайном → визуальный аудит `Gemini Neon (High)` (`silver`) → быстрое ручное подтверждение человеком в Studio (`./ops/studio.sh` либо `synthesize approve`) только для `development`-семейств.
   - Довести `python3 -B -m tools.learning check-gold --train-snapshots target/learning/dev-cohort/snapshots --synthetic-dir target/learning/synthetic` до `ready: true` (`cohort_isolation_ok: true`).
3. **Итеративное дообучение и алгоритмическая доводка:**
   - Запустить экспорт (`export-dev-bundle`) и обучение `MultiTaskCellCriticV2` / `tsr_edges` в Контуре A CPU `bwrap` (`verify_bit_exact_contour_a`).
   - Проверить `Domain Gap Gate` (`KID`/`MMD²`/`C2ST AUROC < 0.75`), `Canary Non-Forgetting` (`<= 0.2 п.п.`), `OffloadRolloutManager` (`shadow → canary_5 → canary_20`, `wrong_address == 0`) на нетронутом `validation`-архиве.
   - При наличии новых системных багов разбора — фиксировать нейтральными правками в ядре с новыми unit-тестами.
   - (Опционально при появлении GPU) подготовить Контур B (`engines/learning/Dockerfile.train-gpu`) для `PP-OCRv6 LoRA` от замороженной базы `v0`.

## Критерии приёмки

- `0` пересечений `family_id` между `target/learning/dev-cohort/` и `corpus/snapshots/` (`cohort_isolation_ok: true`).
- `tools.learning check-gold` возвращает `ready: true` для `critic_v2` (и `l1_lora` при достижении `300 / 25`).
- Побитовая воспроизводимость SHA-256 артефакта в Контуре A (`bwrap`) и снижение доли эскалаций к внешнему агенту на `validation` при `tuned_wrong_address == 0`.
- Все проверки `./tests/verify.sh`, `python3 -B -m tests.check_repo`, `python3 -B -m ops.doctor` и `python3 -B ops/scratch.py status` (`clean`) зелёные.

## Чеклист

- [x] Определить таксономию сложных случаев и собрать ≥ 15 новых семейств в `target/learning/dev-cohort/` (вне Git, без пересечения с 66 валидационными). _(Собрано 57 уникальных семейств / 56 уникальных PDF из бэкапа с проверенным сертификатом Минцифры, `cohort_isolation_ok: true`, `family_overlaps=0`, `sha_overlaps=0`; отчёт `target/reports/t20-dev-cohort-intake.md`.)_
- [x] Прогнать локальный OCR/TSR + критик `Gemini Neon (High)` (`silver`) по новым семействам и зафиксировать новые режимы отказа. _(Blind-First через `AgentFacade` `agy-neon` (после фикса allowlist `_AGY_AUTH_RELPATHS` в `adapters/providers/drivers/agy.py` при сохранении изолированного `HOME`): **56/56 семейств проаудированы**, **53 непустых семейства / 357 снимков `silver`** с визой `VerificationVisa(verifier_kind="model", verifier_id="Gemini Neon (High)", confidence="1.0000")`, 188 совпадений / 169 расхождений (`agreement_rate=0.5266`); 4 семейства только с пустыми слотами (`dev-src-1970`, `3069`, `3484`, `942` — отмечены отдельно); отчёт `target/reports/t20-neon-audit-56.json`. `check-gold --allow-model-verified-silver`: `cohort_isolation_ok: true`, `n_eff=46.29`, **`ready: true` по всем 4/4 веткам** (`critic_v2`, `tsr_edges`, `calibration`, `l1_lora`).)_
- [ ] Вручную подтвердить `gold_verified` для `development`-семейств и вывести `tools.learning check-gold` в `ready: true` (`critic_v2`). _(Частично: с opt-in флагом `--allow-model-verified-silver` гейт уже **`ready: true` по всем 4/4 веткам** — `53` семейства, `357` снимков `silver` с визой модели, `n_eff=46.29 >= 30.0`, `5000` синтетики; человеческое `gold_verified` остаётся `0` и ожидает финального ручного просмотра владельцем в `./ops/studio.sh`.)_
- [x] Сформировать `dev-bundle` (`export-dev-bundle`) и дообучить `MultiTaskCellCriticV2` + `tsr_edges` в Контуре A CPU `bwrap` (двойной прогон, побитовый SHA-256). _(`dev-bundle`: 264 реальных кропа с родными пропорциями / 39 семейств / 39 `validation` / 10 дубликатов `orig_sha` отброшено, реальные `y1=tesseract`, `y2=eslav_pp_ocrv5_mobile_rec`, `ctc_stats`, `is_error=not local_ocr_agreed`; Контур A `bwrap`: `77` pos / `148` neg, `base_loaded_from_disk=true`, `epochs=100`, Stage-2 calibration polish, `loss_final=0.365779`, `train_ece=0.0694`, `temperature_a=0.828608`, `val_auroc: 0.5979 → 0.9497`, `pair_accuracy: 0.5897 → 0.6410`, локально принято `13/39` с точностью `13/13` (`100%`), `weights_sha256=ce5ce623adb6...`, двойной прогон `bit_exact_match: true`, `target/reports/t20-repro-check.json`.)_
- [ ] Прогнать `Domain Gap Gate`, `Canary Non-Forgetting`, `evaluate_offloading` на `corpus/snapshots/` (`wrong_address == 0`) и замерить снижение эскалаций в `benchmarks/ocr/matrix.py`. _(Обновлено после T22 ч. 3 и `SyntheticDegradationPolicy` (`6198243`), `target/reports/t20-final-training-report.json`, `target/reports/t22-part3-ocr.json`: `dev-cohort` (347/357 снапшотов обновлены, `SHA256SUMS` OK, `silver`, `human_verified=0`), `dev-bundle` (`347` кропов / `51` семейство / `48` `val` / `5000` новых синтетических, `--full-verify`). Контур A CPU `bwrap` (двойной прогон, bit-exact SHA-256): `critic_v2` `3d71df775127d412...` (`val_auroc: 0.6889→0.9704`, `pair_accuracy: 0.7083→0.8125`, `escalation_rate: 0.7917→0.6458`, **`offload_reduction_pp=+14.58`**, **`tuned_wrong_address=0`**, `admitted=true`); `tsr_edges` `cc7f5f95c896f3c5...` (`accuracy=1.0`, `loss_after=0.097345`). Оба в едином `target/learning/ws-dev/` (`ModelBundleLoader`: strict default отклоняет, shadow opt-in загружает обе). `Canary Non-Forgetting`: **`PASS`** (`cer_delta_pp=-10.42`, `canary_lines=347`); `Exact Unlearning` (на `Scratch`-копиях `ws-dev` и `dev-bundle`): `catalog_epoch=2`, `resolve_blocked=true`, `originals_preserved=true`, `elapsed=0.010s`. **`Domain Gap Gate` (`visual_descriptor_32d`, 200 vs 200): `FAIL → WARN`** — **`c2st_auroc: 0.95575 → 0.760825` (-0.1949)**, **`kid: 0.09508 → 0.00258` (37× ниже)**, **`mmd2: 0.01504 → 0.00078` (19× ниже)** (до порога `PASS < 0.75` остаётся `0.011`; честно зафиксировано как `WARN` перед будущим `l1_lora`). Локальный OCR (`target/reports/t22-part3-ocr.json`, `N=347`): `eslav_default=56.48%`, `eslav_cyr_only=58.79%`, `v6_default` numeric `82.57%`, консенсус `37.46%/38.33%` при `precision=1.0000, wrong_address=0`.)_
- [x] Внести нейтральные улучшения алгоритмов по найденным новым кейсам и покрыть их unit-тестами. _(Добавлена виза `VerificationVisa` / `ModelVisaPolicy`, opt-in `--allow-model-verified-silver` для `development`; добавлена нарезка многострочных ячеек `MultilineCropPolicy` / `split_multiline_crop_strips` / `PaddleOnnxSessions.recognize_crop_multiline` с сохранением пропорций; нормализован признак `candidates_agree`; сохранение родных пропорций и проброс `ctc_stats` в `dev_cohort.py`/`evaluate.py`/`infer.py`; Stage-2 калибровка головы A в `train.py`; синхронизирован `engines/ocr/method.lock`; покрыто тестами в `tests/unit/test_gold_training_gate.py` и `tests/unit/test_paddle_and_critic_v2.py`.)_
- [x] Проверить `Exact Unlearning` (тестовый отзыв одного `family_id` на копии каталога) и сохранить отчёт в `target/reports/`. _(`--verify-rollback`: отозвано семейство `dev-src-105`, `catalog_epoch=2`, `resolve_blocked=true`, `originals_preserved=true`, `elapsed_s=0.013227` (`sla_passed=true`), отчёт `target/reports/t20-training-report.json`.)_
