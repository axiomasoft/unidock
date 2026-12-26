# Паритет и полнота расширения смет (`estimates-extension-parity`)

- **Позиция:** Задача 18 (Сессия 3 — предметный модуль `extensions/estimates/`: паритет и перенос наработок)
- **Зависит от:** `host-integration-protocol-hardening` (построчные `address/1` и физические координаты в `snapshot_bridge.py`)
- **Разблокирует:** перевод внешнего хоста со старого сметного пайплайна на `unidock` (`primary`) и вывод дублирующего кода из эксплуатации
- **Связанная документация:** [Предметные модули (D12)](../../docs/architecture/domain-modules.md) · [Протокол оценки](../../docs/internals/evaluation-protocol.md) · [Схемы и миграции](../../docs/reference/schemas.md)

## Цель

Довести `extensions/estimates/` (v2.2.0) до полного функционального паритета для производственных российских сметных форматов (XLSX/XLS/ODS, ГГЭ XML, GSFX, Smeta.ru, 11-графка МДС 81-35, многостраничные сканы) и сделать конвертацию в канонические контракты без потерь провенанса, сохраняя строгую изоляцию доменной логики внутри `extensions/estimates/` (без импорта в ядро).

## Контекст

Базовый контур `extensions/estimates/` (словари РФ-2026, вычислитель формул ВОР, базовые проверки КС-2/КС-3/БИМ/РИМ, триаж, `wire_v3`, промпты и защита обучающих когорт) уже готов. Однако аудит при подключении внешнего хоста показал конкретные пробелы, из-за которых часть реальных документов пока вынужденно уходит на устаревший парсер хоста или требует обходного слоя в sidecar-мосте.

## Объём работ

### P1 — критичные пробелы `extensions/estimates/` и контрактов

1. **Заполнение `source_sheet_name` в `EstimateExtension.analyze()`.**
   - Пробрасывать имя исходного листа из `block.metadata["sheet_name"]` в выходную структуру сметы для однозначной трассировки.

2. **Скрытые структурированные листы Smeta.ru (`Source`, `SmtRes`, `EtalonRes`, `ClcRes`).**
   - Сейчас эти листы находятся в `service_sheets.exclude_exact` в `extensions/estimates/model.json` и отбрасываются как служебные, хотя содержат полный структурированный источник данных.
   - Вынести их из `exclude_exact` в отдельный признак структурированного источника и реализовать извлечение в `extensions/estimates/engine/extractor.py`.

3. **Единая автодиспетчеризация raw-парсеров внутри `EstimateExtension`.**
   - `extensions/estimates/parsers/{gge,gsfx,fns,arps}.py` не вызываются автоматически из `EstimateExtension.analyze()`.
   - Встроить диспетчеризацию в `extensions/estimates/engine/extractor.py` (либо отдельный `RawEstimateDispatcher` внутри `extensions/estimates/`).

4. **Lossless-конвертер `unidock_to_attached_v2(..., include_provenance=True)`.**
   - В `extensions/estimates/contracts/mapping.py:233-340` сейчас отбрасываются `address/1`, `sections[]`, `columns[]`, `work_types[]`, `gaps[]`, `validation_status`, `validation_notes`, `stitch_report`, `unit_base`, `unit_multiplier`, `extra_columns`, `cell_states`.
   - Добавить lossless-режим (с сохранением обратной совместимости по умолчанию) и покрыть round-trip тестом.

5. **ГГЭ XML (`extensions/estimates/parsers/gge.py`).**
   - Добавить нормализацию кириллических омоглифов XML-тегов.
   - Обеспечить полную поддержку кодировок `UTF-16LE`/`UTF-16BE`/`CP1251`.
   - Поддержать все 8 семейств схем: `gge_bim`, `gge_rim`, `gge_vor`, `gge_market_analysis`, `gge_object_estimate`, `gge_summary_estimate`, `gge_costs_summary`, `gge_explanatory_note`.
   - Реализовать полное дерево концовок (`SummaryTree`).

6. **GSFX (`extensions/estimates/parsers/gsfx.py`).**
   - Реализовать полный маппинг глав, позиций, ресурсов, коэффициентов, каталогов индексов и ТЗМ-2022.
   - Добавить рекурсивную опись вложений контейнера с сохранением связей с исходным пакетом.

7. **11-графка МДС 81-35 и разбор совмещённых ячеек (`extensions/estimates/engine/columns.py`, `verification/arithmetic.py`).**
   - Добавить детектор и перестановку граф `6 ↔ 7` для 11-графочной формы МДС 81-35.
   - Поддержать разбор двухэтажных ячеек (`splitTwoStoryCell`), совмещённой графы количества и единицы измерения (`splitQuantityAndUnit`) и мультипликативных коэффициентов (`parseMultiplier`).

8. **Контракт предварительной описи позиций `PositionManifest` (`exact` / `estimated` / `unknown`).**
   - Добавить схему и генератор предварительной описи позиций в `extensions/estimates/` и `urn:unidock:ext:estimates:1` (строгое различение `exact` vs `estimated` vs `unknown` для планирования окон анализа и добора только пропущенных позиций; обязательными считаются только `exact`).

### P2 — полнота 4-уровневого верификатора, перестановка сканов и защита промптов

9. **Полный паритет 4-уровневого верификатора (`extensions/estimates/verification/`).**
   - Проверки НР/СП по 812/пр и 774/пр с двойным округлением (режимы A/B).
   - Поэлементная проверка стоимости позиций и итогов разделов.
   - Детектор пропусков номеров позиций.
   - Калькулятор и верификатор УСН с учётом компенсации входного НДС.
   - Проверки покрытия стоимости и НМЦК.
   - Нормативный аудит 2026 (`209/пр`, `210/пр`, `42/пр`).

10. **Перестановка перепутанных страниц скана (`extensions/estimates/engine/stitcher.py`).**
    - Добавить `reorder_auto` (по непересекающимся диапазонам номеров позиций) и явный `reorder_by_page_order` без повторного запуска OCR/VLM.

11. **Санитайзер недоверенного текста документа при эскалации промптов.**
    - Добавить `UntrustedDocumentSanitizer` (в `extensions/estimates/contracts/prompts.py` или `adapters/extensions/`) для безопасной передачи фрагментов документа во внешние модели.

## Критерии приёмки

- Все изменения локализованы в `extensions/estimates/` (и, при необходимости, в нейтральных интерфейсах `adapters/extensions/` без предметных утечек в ядро).
- Расчёты выполняются строго на `Decimal` (без `float`), с явным различением `0`, `""`, `absent`, `gap` и сохранением привязки к `address/1`.
- Скрытые листы Smeta.ru, 8 семейств ГГЭ XML, вложения GSFX и 11-графка МДС 81-35 покрыты модульными и корпусно-регрессионными тестами; `unidock_to_attached_v2(..., include_provenance=True)` проходит lossless round-trip.
- Пройдены `python3 -B -m tests.check_repo`, `python3 -B -m unittest tests.unit.test_package_boundary`, линтер `extensions/ruff.toml` и тесты `extensions/estimates/`.

## Чеклист

- [ ] Пробрасывать `source_sheet_name` из `block.metadata["sheet_name"]` в `EstimateExtension.analyze()`.
- [ ] Вынести листы Smeta.ru (`Source`, `SmtRes`, `EtalonRes`, `ClcRes`) из `service_sheets.exclude_exact` в отдельный признак и реализовать их разбор в `extractor.py`.
- [ ] Встроить автодиспетчеризацию `parsers/{gge,gsfx,fns,arps}.py` в `EstimateExtension.analyze()`.
- [ ] Реализовать lossless-режим `unidock_to_attached_v2(..., include_provenance=True)` в `extensions/estimates/contracts/mapping.py`.
- [ ] Доработать `parsers/gge.py`: нормализация кириллических омоглифов, `UTF-16LE`/`UTF-16BE`/`CP1251`, 8 семейств схем и дерево концовок (`SummaryTree`).
- [ ] Доработать `parsers/gsfx.py`: полный маппинг глав/позиций/ресурсов/коэффициентов/индексов/ТЗМ-2022 и рекурсивная опись вложений.
- [ ] Реализовать 11-графку МДС 81-35 (swap `6 ↔ 7`), разбор двухэтажных ячеек, совмещённой графы количества/единицы и мультипликативных коэффициентов.
- [ ] Добавить контракт `PositionManifest` (`exact` / `estimated` / `unknown`) в `extensions/estimates/` и схему `urn:unidock:ext:estimates:1`.
- [ ] Закрыть паритет 4-уровневого верификатора (НР/СП 812/пр & 774/пр с двойным округлением A/B, стоимость позиций, пропуски номеров, итоги разделов, УСН с компенсацией входного НДС, покрытие стоимости, НМЦК, аудит 209/пр, 210/пр, 42/пр).
- [ ] Добавить `reorder_auto` и `reorder_by_page_order` в `extensions/estimates/engine/stitcher.py`.
- [ ] Добавить санитайзер недоверенного текста (`UntrustedDocumentSanitizer`) для эскалаций промптов.
- [ ] Прогнать `python3 -B -m tests.check_repo`, `python3 -B -m unittest tests.unit.test_package_boundary`, проверки `extensions/ruff.toml` и тесты `extensions/estimates/`.
