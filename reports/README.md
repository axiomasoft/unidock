# Проверяемые результаты опытов

Здесь собраны опубликованные результаты по номеру этапа. Читатели, службы, сборка образов и миграции от этого каталога не зависят. Команды запускаются из корня проекта.

| Этап | Что сохранено | Как проверить |
|---|---|---|
| 02 | [Два развёртывания 0.2.0](02/docker-runs.txt) | Контрольные суммы |
| 03 | [71 вход на 0.2.0](03/corpus.csv) | [Протокол и формат](../docs/corpus.md) |
| 04 | [Office](04/office.csv), [проверки](04/office-checks.txt), [объём хранения](04/office-storage.txt) | [Условия замеров](../docs/office.md) |
| 05 | [Сводка](05/pdf.csv), [опыт E05](05/pdf-e05.json), [ресурсы](05/pdf-resources.json) | `python3 -B ops/check-pdf.py` |
| 06 | [Опись E07](06/inventory.csv), [протокол](06/protocol.txt) | `python3 -B ops/check-search.py` |
| 07 | [Регрессия 0.7.0](07/corpus.csv), [синтетическая матрица](07/matrix.md), [показатели по классам](07/summary.json) | [Приёмка](../docs/integration.md) и `./ops/verify-eval.sh` |
| 08 · исходный профиль | [Tesseract best до обучения](08/tesseract-best.json) | [Сравнение с E05](../docs/pdf.md#сравнение-на-прежних-примерах), `python3 -B ops/verify-tesseract.py` и `./ops/verify-pdf.sh` |
| 08 · перенос | [Два импорта](08/imports.json), [0.2.0 и 0.7.0](08/legacy.txt), [восстановление и возврат](08/recovery.json) | [Приёмка](../docs/migration.md) и `python3 -B ops/check-08.py` |
| 08 · модели | [Испытание](08/learning.json), [повтор](08/repeat.json), [связи после отзыва](08/provenance.json) | [Условия](../docs/learning.md) и `./ops/verify-learning.sh` |
| 09 | [Сравнение сборок и замер очереди](09/platform.json) | [Приёмка](../plan/09-done-platform.md) и `python3 -B ops/check_regression.py --stage 09 "$REPORT"` |
| 10 | [XLS, Workbook в DOC и сводка по форматам](10/xls.json) | [Приёмка и ZIP](../plan/10-done-xls.md) и `python3 -B ops/check_regression.py "$REPORT"` |
| 11 | [Два клиента и сверка с 10](11/host-read.json) | [Контракт](../docs/host-read.md), `python3 -Bu ops/verify-host-read.py` и `python3 -B ops/check_regression.py "$REPORT"` |
| 12 | [Ступени и восстановление](12/capacity.json), [слои E04](12/layers.txt), [контроль](12/regression.json) | [Условия](../docs/storage.md) и `python3 -B ops/check-capacity.py` |
| 13 | [Решения по целям и сравнение](13/hybrid.json), [регрессия](13/regression.json) | [Имитатор и повтор](../docs/hybrid.md), `python3 -B ops/check-hybrid.py` |
| 14 | [Профили, наблюдения, адреса и отзыв](14/ocr.json), [регрессия](14/regression.json) | [Ограничения и повтор](../docs/ocr.md), `python3 -B ops/check-ocr.py` |
| 15 | [Опись, два импорта, доставка и возврат](15/shadow.json), [регрессия](15/regression.json) | [Границы G13](../docs/shadow.md), `python3 -B ops/check-shadow.py` и `python3 -Bm ops.shadow.tests -v` |

```bash
(cd reports && sha256sum --quiet -c SHA256SUMS)
```

Время, идентификаторы одноразовых БД и адреса зависят от запуска. При сравнении разных сборок сверяйте материалы и содержимое наблюдений по протоколу этапа. Ключи и документы сюда не помещать.

## Срок хранения

- Для каждого нового опыта сохраняйте только проверенные публичные результаты в отдельной подпапке. При осознанном обновлении пересоберите опись командой `(cd reports && LC_ALL=C sha256sum [0-9][0-9]/* > SHA256SUMS)` и сверьте изменения перед коммитом.
- Когда эксперимент выведен из состава приёмки, его каталог можно убрать вместе со ссылками, строками описи и проверками конкретного отчёта. Для восстановления исторического результата используйте соответствующий коммит. Не удаляйте по этому правилу эталоны, миграции и контракты.
- Закрытые отчёты остаются в `corpus/runs/`. Рабочие распаковки находятся в `corpus/unpacked/`, сборки и временные файлы в `target/`. Все три каталога исключены из Git.
- [Корпус](../corpus/), [историческая лаборатория](../plan/lab/), [исследования](../research/) и контрольные примеры в исходниках имеют отдельное назначение. Их целостность проверяется независимо.
