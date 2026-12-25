# unidock · универсальное хранилище документов

Автономный **независимый от конкретных хостов** Docker-пакет для чистого разбора, анализа и компактного адресуемого хранения документов сложных форматов. Установка владеет собственной базой PostgreSQL 19 и томами. **Пакет не зависит ни от какого внешнего приложения и не содержит интеграций с ними**: любое хост-приложение (например, Agelto) подключает контейнер `unidock` через конфигурацию, передаёт файлы по протоколу D18, а затем считывает нормализованные наблюдения для собственного предметного анализа.

[Документация](docs/README.md) · [Архитектура](docs/architecture/overview.md) · [Стандарт структуры](docs/architecture/repo-standard.md) · [Установка](docs/getting-started/installation.md) · [API хоста](docs/integration/host-api.md) · [Схемы](docs/reference/schemas.md) · [Бэклог](backlog/README.md)

## Зачем нужен пакет

Один раз получить файл и сохранить его версию. Полно разобрать содержание, сохранить его в PostgreSQL 19 по устойчивым адресам (сжатые блоки `zstd1` с совместимостью со старыми `json1`), явно показать пропуски и дать разным обработчикам возвращаться к конкретной странице, ячейке или вложению без повторной загрузки и повторных вызовов моделей.

## Структура репозитория

| Каталог | Назначение |
|---|---|
| `crates/`, `bins/` | Rust workspace: библиотеки ядра и два бинарника (`unidock`, изолированный `reader-worker`) |
| `migrations/` | Миграции PostgreSQL 19 (`pg19/001..011`), скрипты установки (`install/`), базовые сиды (`seeds/`) и SQL получателя (`consumer/`) |
| `schemas/` | Единственный источник JSON Schema (`v1/`, `host/v1/`, `reader/v1/`, `ocr/v1/`, `eval/v1/`) и опись `SHA256SUMS` |
| `adapters/` | Чистые Python-пакеты: клиент/SDK хоста (`host/`), контракт плагинов D12 (`extensions/`), OCR (`ocr/`), пакетное чтение (`batch/`), провайдеры (`providers/`) |
| `extensions/` | Автономные предметные модули D12 (`estimates/`, `tz/`) со своими схемами, моделями и сидами вне ядра |
| `engines/` | [Манифесты, lock-файлы, зависимости и скрипты подготовки движков](engines/README.md) (`tesseract/`, `ocr/`, `learning/`) |
| `deploy/`, `ops/` | Docker Compose, Dockerfile, профили, `demo-paths.json`, сборка, демонстрация, пакетное чтение, резервирование и `scratch.py` |
| `tools/` | Чистые Python-инструменты оценки, изолированного обучения и безопасности (`eval/`, `learning/`, `security/`) |
| `docs/` | Актуальная документация пакета (VitePress, 5 тематических разделов) |
| `backlog/` | Открытые задачи развития и приёмки ([backlog/README.md](backlog/README.md)) |
| `benchmarks/` | Обвязка локального корпуса, регрессия, SQL замеров (`sql/`) и [контрольный baseline](benchmarks/baseline/README.md) |
| `tests/` | Автопроверки, модульные (`unit/`), живые верификаторы (`verify/`), `integration/`, `migration/`, `shadow/`, `fixtures/` |
| `corpus/` | Регрессионный архив (выгрузки в `corpus/runs/` вне Git) |

## Быстрый старт

Из корня репозитория (Linux x86-64, Rust 1.99.1, локальный кэш Cargo, Docker с `postgres:19.0-trixie`, Python 3.11+):

```bash
./ops/build.sh
docker compose -f deploy/compose.yaml up -d --wait
python3 -Bu -m ops.batch --directory /absolute/path/to/inputs
```

Для встроенного контрольного корпуса используйте `python3 -Bu -m benchmarks.corpus batch`. Итог и ссылки на страницы наблюдений записываются в `target/batch/run-…/summary.txt`. Подробности: [пакетная обработка](docs/integration/batch.md) и [установка](docs/getting-started/installation.md).

```bash
python3 -B -m ops.demo
docker compose -f deploy/compose.yaml exec -T app /unidock ready
docker compose -f deploy/compose.yaml exec -T app /unidock storage
docker compose -f deploy/compose.yaml stop
```

## Подключение хост-приложения

Единственный межпроектный путь — универсальный протокол D18 через локальный Unix-сокет: `host.ingest`, `host.status` и `host.read`. Хост адаптирует поведение контейнера конфигурацией (`FS_RUNTIME`, привязки сокета, политики), не получая доступа к SQL, Docker или томам данных.

- [API хоста (`host.read`) и Wire v1](docs/integration/host-api.md) — пагинация, точные адреса, проверка прав и кадры wire v1.
- [Подключение хост-приложения](docs/integration/host-integration.md) — разделение ответственности, настройка, режимы перехода (`legacy` → `retired`) и условия отката.

## Проверка и контрольный baseline

```bash
./tests/verify.sh
python3 -B -m tests.check_repo
python3 -B -m unittest discover -s tests -p 'test_*.py'
python3 -Bu -m benchmarks.corpus verify
python3 -B ops/scratch.py status
```

Контрольный срез для регрессии хранится в [benchmarks/baseline/](benchmarks/baseline/README.md). Разовые и сессионные отчёты сохраняются в `target/reports/` (вне Git). Полная карта команд и правила работы с временными файлами — в [docs/reference/commands.md](docs/reference/commands.md).

## Состояние и развитие

Ключевые архитектурные решения (`D00–D18`) закреплены в тематических разделах [документации](docs/architecture/overview.md#навигация-по-архитектурным-решениям-d00d18), сводка готовности — в [docs/reference/readiness.md](docs/reference/readiness.md), открытые задачи — в [backlog/README.md](backlog/README.md).
