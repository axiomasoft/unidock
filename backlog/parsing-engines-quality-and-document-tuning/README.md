# Проработка сложных документов, шлифовка движков и рост показателей парсинга (`parsing-engines-quality-and-document-tuning`)

- **Позиция:** Задача 22 (Сессия 3 — следующая; шлифовка качества разбора и движков)
- **Зависит от:** PR #2 (архитектурный рефакторинг, ациклический DAG `adapters/ocr/`, `ModelBundleLoader`, `TrainerRegistry`, `BaseDomainModule` — выполнено)
- **Разблокирует:** завершение `hard-case-mining-and-local-model-training` (`T20`) и подготовку к `d15-independent-acceptance` (`T15`)
- **Связанная документация:** [5-уровневый каскад](../../docs/architecture/cascade-schemes.md) · [Предметные модули (D12)](../../docs/architecture/domain-modules.md) · [Контуры обучения](../../docs/internals/learning-pipeline.md) · [Протокол оценки (D10/D15)](../../docs/internals/evaluation-protocol.md) · [Карта команд](../../docs/reference/commands.md)

## Цель

Системно проработать сложные документы, дошлифовать движки разбора (Office, PDF, OCR, TSR, геометрия, сборка страниц и предметные модули) и измеримо улучшить показатели парсинга на регрессионном корпусе (71 документ, 14 визуальных) и изолированной когорте `development` (56 PDF / 57 семейств), строго удерживая `wrong_address == 0` и изоляцию когорт `D15`.

## Контекст (живые метрики до начала работ)

- **Регрессионный корпус (14 визуальных документов, `target/reports/audit-iter8.json`):** `2/14` pass (`101` `missing_blocks`, `37` `critical_mismatches`, `24` `topology_diffs`, `native_gaps=0`).
- **Локальный OCR на `dev-cohort` (274 кропа, `target/reports/t20-local-ocr-comparison.json`):**
  - `tesseract-best`: `61.68%` (`169/274`);
  - `eslav_pp_ocrv5_mobile_rec`: `32.85%` (`90/274`);
  - `pp_ocrv6_rec_cyrillic`: `19.34%` (`53/274`);
  - oracle `Tesseract ∪ best ONNX`: `66.79%`;
  - двуголосный консенсус `Tesseract == PP-OCRv5`: `27.74%` покрытия (`76/274`) при **`precision=1.0`** (`100.0%`).
- **Критик `MultiTaskCellCriticV2` (Контур A CPU `bwrap`):** на `dev-bundle` дал `val_auroc: 0.5979 → 0.9497`, `pair_accuracy: 0.5897 → 0.6410`, `offload_reduction_pp=+15.38` при `tuned_wrong_address=0` (`threshold=0.85`).
- **Готовая база после PR #2:** чистый ациклический DAG `adapters/ocr/` (без `layout/`), `TableDetectionOrchestrator`, `ModelBundleLoader` / `ManifestOnnxRuntime`, единый `TrainerRegistry` / `TrainingSpec v1`, `BaseDomainModule` SDK, `0` god-функций и строгие ratchets в `tests/check_repo.py` и `tests/unit/test_package_boundary.py`.

## Критерии приёмки

- Свежий срез метрик «до/после» сохранён в `target/reports/` (без затирания baseline без осознанного решения).
- Существенное снижение `missing_blocks`, `critical_mismatches` и `topology_diffs` на 14 визуальных документах корпуса при сохранении `wrong_address == 0` и `native_gaps == 0`.
- Повышена точность ONNX-голосов (`eslav_pp_ocrv5_mobile_rec`, `pp_ocrv6_rec_cyrillic`) и увеличено покрытие 100%-точного двуголосного консенсуса `Tesseract == Paddle` (`27.74% → ≥ 45–50%`, `precision == 1.0`).
- Обученные артефакты (`MultiTaskCellCriticV2`, `tsr_edges`) проверены через `ModelBundleLoader` в боевом маршруте каскада; `eval`/`D15` остаются закрытыми гейтом `gold_verified`.
- Все исправления нейтральны (без доменного/глиф-хардкода), покрыты unit-тестами, `engines/ocr/method.lock` синхронизирован, `./tests/verify.sh` и `ops/scratch.py status` (`clean`) зелёные.

## Чеклист

- [ ] Провести свежий базовый аудит (`benchmarks.corpus.synthesize audit`, `benchmarks.corpus verify`, срез по `dev-cohort`) и классифицировать топ-режимы отказа по категориям (пропущенные блоки, топология таблиц, критика чисел, многострочные ячейки, печати/перекосы, нативные форматы).
- [ ] Доработать детекцию таблиц, геометрию и сборку страниц (`adapters/ocr/{geometry,detection,assembly,verification}/`): сократить `missing_blocks` и `topology_diffs` на 14 визуальных документах корпуса (безрамочные/частично разлинованные таблицы, сложные шапки, многостраничная склейка, печати поверх чисел, 90/270° и перекос).
- [ ] Откалибровать и дошлифовать локальные движки распознавания (`adapters/ocr/engines/`, `arbitration/`): выяснить причины просадки `eslav_pp_ocrv5_mobile_rec` (`32.85%`) и `pp_ocrv6_rec_cyrillic` (`19.34%`) (препроцессинг, масштаб/паддинг, нарезка многострочных кропов, декодирование CTC/словаря), поднять точность ONNX-голоса и долю 100%-точного двуголосного консенсуса `Tesseract == Paddle` (`27.74% → ≥ 45–50%`).
- [ ] Подключить и провалидировать дообученный `MultiTaskCellCriticV2` (и `tsr_edges`) через `ModelBundleLoader` в боевом маршруте каскада, проверить снижение эскалаций при `wrong_address == 0`.
- [ ] Проработать краевые кейсы нативных форматов (`crates/readers/`: XLSX/XLSB/ODS/XLS/DOCX/DOC/RTF/XML/GSFX/born-digital PDF) и предметных модулей (`extensions/{estimates,tz,procurement_reconcile}/` на `BaseDomainModule`) на сложных реальных документах.
- [ ] Закрепить каждый исправленный класс сбоев нейтральными unit-тестами, синхронизировать `engines/ocr/method.lock` и сохранить сравнительный отчёт «до/после» в `target/reports/`.
