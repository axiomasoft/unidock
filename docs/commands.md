# Карта команд после этапа 16

[Пакетный запуск](batch.md) · [Инструкции по установке](docker.md) · [Приёмка](../plan/README.md)

В `ops` на fc08930 был 51 файл в корне и 105 во всём дереве. Сейчас в нём шесть файлов вместе с `__init__.py`. Эксплуатация включает сборку, демонстрацию, пакетное чтение, резервирование и управление временными файлами. Каталоги `tests`, `benchmarks` и `experiments` содержат испытания, измерения и исследования. У всех Python-модулей ниже точка запуска из корня — `python3 -Bm ИМЯ`, с немедленным выводом — `python3 -Bum ИМЯ`. Ключи и пути после имени сохраняются. Архивные поручения содержат команды своего среза.

| Раньше в ops | Сейчас |
|---|---|
| build.sh, demo.py, volumes.py | Пути сохранены. Для сборки под отдельным тегом задайте `FS_IMAGE_TAG` до вызова `./ops/build.sh` |
| corpus.py, corpus_report.py, check_regression.py, compare_xls.py | `benchmarks.corpus`, `benchmarks.corpus_report`, `benchmarks.check_regression`, `benchmarks.compare_xls` |
| check-capacity.py, verify-capacity.py, measure-pdf.py | `benchmarks.check_capacity`, `benchmarks.verify_capacity`, `benchmarks.measure_pdf` |
| verify-host-read.py, verify-xls-zip.py, verify-docker.py, verify-shadow.py | `tests.verify_host_read`, `tests.verify_xls_zip`, `tests.verify_docker`, `tests.verify_shadow` |
| check-decisions.py, check-search.py, check-08.py, check-shadow.py | `tests.check_decisions`, `tests.check_search`, `tests.check_08`, `tests.check_shadow` |
| test_corpus.py, test_installation.py, reject-version.py | `tests.test_corpus`, `tests.test_installation` (через `./tests/verify-database.sh`), `tests.reject_version` |
| verify.sh, check-readers.sh, cluster.sh и verify-*.sh кроме PDF и обучения | Те же имена в `tests/`. Для всей проверки ядра запустите `./tests/verify.sh` |
| integration, migration, shadow | `tests.integration`, `tests.migration`, `tests.shadow` |
| pdf, ocr, hybrid, learning | `experiments.pdf`, `experiments.ocr`, `experiments.hybrid`, `experiments.learning` |
| check-pdf.py, read-pdf.py, verify-tesseract.py | `experiments.check_pdf`, `experiments.read_pdf`, `experiments.verify_tesseract` |
| check-hybrid.py, verify-hybrid.py, check-ocr.py, verify-ocr.py | `experiments.check_hybrid`, `experiments.verify_hybrid`, `experiments.check_ocr`, `experiments.verify_ocr` |
| build-pdf.sh, verify-pdf.sh, verify-learning.sh | Те же имена в `experiments/` |

## Временные файлы

Для разовой команды, включая старые проверки P04, используйте `python3 -B ops/scratch.py run КОМАНДА АРГУМЕНТЫ`. Например, `python3 -B ops/scratch.py run python3 -B plan/lab/p03/verify.py`. Скрипты сборки и стендов включают эту обёртку сами. Для новых испытаний на Python доступен `with Scratch() as work` из `ops.scratch`. Приватный каталог `tmp` в корне репозитория создаётся с правами 0700. У каждого запуска свой `tmp/fs-…/work`. Обёртка передаёт TMPDIR, TMP и TEMP и удаляет каталог при завершении, включая ненулевой код. Эти переменные не перенаправляют чужие программы с жёстко заданными путями.

- `python3 -B ops/scratch.py status` показывает активные, оставшиеся после сбоя и посторонние каталоги. Код 1 означает наличие stale или unmanaged. Этой проверкой завершается и `./tests/verify.sh`. Активные параллельные запуски допустимы.
- `python3 -B ops/scratch.py clean` убирает только осиротевшие каталоги этого механизма. Проверяются владелец, режим, имя, маркер и свободная блокировка. Активные, чужие и ссылки остаются на месте. Не храните результаты внутри work.
- Результаты и контрольные выгрузки остаются в `target/batch`, `corpus/runs` и `reports`. Сборки и зависимости остаются в `target`. Временная подготовка атомарной публикации рядом с файлом назначения и отдельные исторические испытания используют собственные локальные каталоги с уборкой. Внутренние /tmp изолированных контейнеров и Bubblewrap не являются общим /tmp машины. Управление рабочими томами Docker и общими кэшами сюда не входит.

## Исторический контроль

`python3 -Bum benchmarks.corpus verify` печатает путь отчёта после PASS. Для текущего native-regression/4 передайте этот путь в `python3 -Bm benchmarks.check_regression --stage 17 "$REPORT"`. Для сохранённых отчётов 10–16 используйте команду без `--stage 17`. Код для воспроизведения 16 находится в a5fdc24. Для контрольных образов 13–15 нужен их прежний тег, например `FS_IMAGE_TAG=trial-15`. Старые отчёты native-regression/2 сверяются с исходным [эталоном 10](../reports/10/xls.json). Точное воспроизведение старых команд возможно на fc08930. Для native-regression/3 закреплено [соответствие шести SHA](../reports/16/tools.json). Пять модулей переехали в benchmarks, изменились импорты, путь запуска в Bubblewrap и чтение отпечатков. ops/volumes.py сохранил путь и SHA. Все прочие поля сверяются с 10 без замены эталона.

Для скриптов обучения 08 [проверка](../tests/check_08.py) восстанавливает прежнее написание путей перед сверкой SHA замороженных исходников. Матрица 07 включает SHA самого запускающего файла в study. Для нового пути [зафиксирована одна замена](../reports/16/eval.json) в ожидаемой сводке, все остальные байты двух файлов сравниваются как прежде. При `--publish` проверенные копии идут в target. Исторический отчёт сохранён.
