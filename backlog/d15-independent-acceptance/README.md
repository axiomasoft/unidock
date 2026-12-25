# Независимая приёмка D15 (60 семейств) и открытие штатного PDF/OCR (E05)

## Цель

Провести независимую закрытую оценку на 60 новых семействах документов по протоколу [docs/internals/evaluation-protocol.md](../../docs/internals/evaluation-protocol.md) и закрыть условия допуска `E05`/`D15`, блокирующие включение штатного PDF/OCR по умолчанию.

## Контекст

Статистические гейты (`tools/eval/stats.py`), формат полных эталонных слепков (`schemas/eval/v1/reference-snapshot.json`), двухуровневый компаратор (`tools/eval/comparator.py`) и испытательный стенд (`tests/integration/sql/benchmark.sql`) реализованы и проверены на синтетике. Однако живой закрытой выборки из 60 новых семейств с двойной слепой разметкой людей пока нет.

## Критерии приёмки

- Собрано 60 независимых семейств по 8 стратам без пересечений с регрессионным корпусом (71 вход).
- Выполнена двойная слепая разметка с арбитражем: **Krippendorff α ≥ 0.800** (нижняя граница 95% ДИ).
- Эталонные слепки `reference-snapshot/1` сохранены вне Git с описью `SHA256SUMS`.
- Пройдены все 6 условий остановки D15: нет `pending`/`unknown`, доказана идентичность участников, `cluster bootstrap` по `family_id`, `Clopper-Pearson` 95%, `Needleman-Wunsch aligned F1`, ноль ложных подтверждений критичных чисел.

## Чеклист

- [ ] Сформировать закрытый манифест 60 новых семейств по 8 стратам из `schemas/eval/protocol.json` (вне Git).
- [ ] Провести двойную слепую разметку и арбитраж спорных областей; подтвердить `Krippendorff α ≥ 0.800` (95% ДИ).
- [ ] Подготовить полные эталоны `reference-snapshot/1` (`silver → gold_verified`) с проверкой `Decimal`-критиком и геометрией `set_IoU`/`IoNew`.
- [ ] Прогнать полную парную матрицу `источники × маршруты × повторы` (`M1`–`M4`) через `tools/eval/study.py` и `tests/integration/postgres.py`.
- [ ] Проверить статгейты `tools/eval/stats.py` и зафиксировать решение о допуске или ограничениях штатного PDF/OCR в `docs/reference/readiness.md`.

## Готовый CLI приёмки

После сбора реальной закрытой выборки (60 семейств) и двойной слепой разметки людей используйте `tools/eval/acceptance.py`:

```bash
python3 -B -m tools.eval.acceptance validate-manifest /abs/path/manifest.json
python3 -B -m tools.eval.acceptance check-annotations /abs/path/ratings.json
python3 -B -m tools.eval.acceptance promote-archive /abs/path/silver /abs/path/gold --boxes /abs/path/boxes.json
python3 -B -m tools.eval.acceptance evaluate-gates /abs/path/records.json /abs/path/ratings.json --out target/reports/d15-verdict.json
```
