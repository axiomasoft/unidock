# Сбор сложных документов (`development`), дообучение локальных моделей и gradual offloading (`hard-case-mining-and-local-model-training`)

- **Позиция:** Задача 20 (Сессия 2 — расширение выборки и боевое дообучение)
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

- [ ] Определить таксономию сложных случаев и собрать ≥ 15 новых семейств в `target/learning/dev-cohort/` (вне Git, без пересечения с 66 валидационными).
- [ ] Прогнать локальный OCR/TSR + критик `Gemini Neon (High)` (`silver`) по новым семействам и зафиксировать новые режимы отказа.
- [ ] Вручную подтвердить `gold_verified` для `development`-семейств и вывести `tools.learning check-gold` в `ready: true` (`critic_v2`).
- [ ] Сформировать `dev-bundle` (`export-dev-bundle`) и дообучить `MultiTaskCellCriticV2` + `tsr_edges` в Контуре A CPU `bwrap` (двойной прогон, побитовый SHA-256).
- [ ] Прогнать `Domain Gap Gate`, `Canary Non-Forgetting`, `evaluate_offloading` на `corpus/snapshots/` (`wrong_address == 0`) и замерить снижение эскалаций в `benchmarks/ocr/matrix.py`.
- [ ] Внести нейтральные улучшения алгоритмов по найденным новым кейсам и покрыть их unit-тестами.
- [ ] Проверить `Exact Unlearning` (тестовый отзыв одного `family_id` на копии каталога) и сохранить отчёт в `target/reports/`.
