# Контрольный baseline

Этот каталог хранит **только один актуальный контрольный набор** для локальной регрессии и проверок инструментов. Поэтапные папки отчётов (`reports/02..18/`) упразднены.

## Состав

| Файл | Назначение | Кто использует |
|---|---|---|
| `corpus-inventory.csv` | Группы и заявленные форматы 71 входа локального корпуса | `tools/progress.py` |
| `corpus-files.csv` | Контрольные показатели приёма и чтения 71 входа | `tools/progress.py` |
| `regression.json` | Эталонная сводка `native-regression/4` (отпечатки входов, наблюдений, BIFF, runtime) | `benchmarks/corpus/regression.py`, `tools/progress.py` |
| `pdf-placement.json` | Контрольный замер ориентации страниц PDF на 72 DPI | `tools/progress.py` |
| `SHA256SUMS` | Контрольные суммы четырёх файлов выше | `tests/check_repo.py` |

## Куда писать новые прогоны

- Разовые и сессионные отчёты сохраняйте в `target/reports/` (исключён из Git).
- Закрытые прогоны корпуса сохраняются в `corpus/runs/` (исключён из Git).
- Полная история прежних поэтапных отчётов `reports/02..18/`, а также удалённые `integrations/agelto/` и `agelto-inventory.json` (убраны для строгой независимости пакета от конкретных хостов), сохранены в Git на коммите `8b10856`.

## Осознанное обновление baseline

1. Замените нужный файл свежим проверенным результатом.
2. Пересоберите опись:
   ```bash
   (cd benchmarks/baseline && LC_ALL=C sha256sum corpus-files.csv corpus-inventory.csv pdf-placement.json regression.json > SHA256SUMS)
   ```
3. Если обновился один из четырёх контрольных файлов (`corpus-inventory.csv`, `corpus-files.csv`, `regression.json`, `pdf-placement.json`), обновите соответствующие SHA-256 в `CONTROL` внутри [progress.py](../../tools/progress.py).
4. Проверьте: `python3 -B -m tests.check_repo` и `python3 -B -m unittest tests.unit.test_progress`.
