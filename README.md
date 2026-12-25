# fasynthes · файловый синтез

Автономный **независимый от конкретных хостов** Docker-пакет для чистого разбора, анализа и компактного адресуемого хранения документов сложных форматов. Установка владеет собственной базой PostgreSQL 19 и томами. **Пакет не зависит ни от какого внешнего приложения и не содержит интеграций с ними**: любое хост-приложение (например, Agelto) подключает контейнер `fasynthes` через конфигурацию, передаёт файлы по протоколу D18, а затем считывает нормализованные наблюдения для собственного предметного анализа.

[Документация](docs/README.md) · [Архитектура](docs/architecture.md) · [Установка](docs/installation.md) · [API хоста](docs/host-api.md) · [Схемы](docs/schemas.md) · [Решения](DECISIONS.md) · [План работ](plan/README.md)

## Зачем нужен пакет

Один раз получить файл и сохранить его версию. Идеально разобрать содержание, сохранить его в PostgreSQL 19 по устойчивым адресам (цель — сжатые блоки `zstd1` с совместимостью со старыми `json1`), явно показать пропуски и дать разным обработчикам возвращаться к конкретной странице, ячейке или вложению без повторной загрузки и повторных вызовов моделей.

## Структура репозитория

| Каталог | Назначение |
|---|---|
| `crates/`, `bins/` | Rust workspace: библиотеки ядра и два бинарника (`fasynthes`, изолированный `reader-worker`) |
| `migrations/`, `schemas/` | Миграции PostgreSQL 19 (`001..010`), скрипты установки и JSON Schema (`SHA256SUMS`) |
| `adapters/` | Контракты хоста (`adapters/host/*.json`), SQL получателя, адаптеры OCR, пакетов и провайдеров |
| `deploy/`, `ops/` | Docker Compose, Dockerfile, сборка, демонстрация, пакетное чтение, резервирование и `scratch.py` |
| `docs/` | Актуальная документация пакета (архитектура, установка, API, схемы, команды, подключение хостов) |
| `plan/` | Рабочий план этапов 18–21, [реестр задач из исследований](plan/research-backlog.md), заметки сессий (`sessions/`) и [архив](plan/archive/README.md) |
| `benchmarks/` | Обвязка локального корпуса, регрессия и [контрольный baseline](benchmarks/baseline/README.md) |
| `tests/` | Модульные, интеграционные и проверочные сценарии |
| `experiments/`, `engines/` | Исследовательские стенды OCR/обучения и [манифесты подключаемых движков](engines/README.md) (`tesseract/`, опциональные GPU-профили) |
| `corpus/` | Регрессионный архив (выгрузки в `corpus/runs/` вне Git) |

## Быстрый старт

Из корня репозитория (Linux x86-64, Rust 1.99.1, локальный кэш Cargo, Docker с `postgres:19.0-trixie`, Python 3.11+):

```bash
./ops/build.sh
docker compose -f deploy/compose.yaml up -d --wait
python3 -Bu -m ops.batch --directory /absolute/path/to/inputs
```

Для встроенного контрольного корпуса используйте `python3 -Bu -m benchmarks.corpus batch`. Итог и ссылки на страницы наблюдений записываются в `target/batch/run-…/summary.txt`. Подробности: [пакетная обработка](docs/batch.md) и [демонстрация](docs/installation.md).

```bash
python3 -B -m ops.demo
docker compose -f deploy/compose.yaml exec -T app /fasynthes ready
docker compose -f deploy/compose.yaml exec -T app /fasynthes storage
docker compose -f deploy/compose.yaml stop
```

## Подключение хост-приложения

Единственный межпроектный путь — универсальный протокол D18 через локальный Unix-сокет: `host.ingest`, `host.status` и `host.read`. Хост адаптирует поведение контейнера конфигурацией (`FS_RUNTIME`, привязки сокета, политики), не получая доступа к SQL, Docker или томам данных.

- [API хоста (`host.read`)](docs/host-api.md) — пагинация, точные адреса, проверка прав и кадры wire v1.
- [Подключение хост-приложения](docs/host-integration.md) — разделение ответственности, настройка, режимы перехода (`legacy` → `retired`) и условия отката.

## Проверка и контрольный baseline

```bash
./tests/verify.sh
python3 -B -m tests.check_repo
python3 -B -m tests.check_decisions
python3 -B -m unittest discover -s tests -p 'test_*.py'
python3 -Bu -m benchmarks.corpus verify
python3 -B ops/scratch.py status
```

Контрольный срез для регрессии хранится в [benchmarks/baseline/](benchmarks/baseline/README.md). Разовые и сессионные отчёты сохраняются в `target/reports/` (вне Git). Полная карта команд и правила работы с временными файлами — в [docs/commands.md](docs/commands.md).

## Состояние и развитие

Ключевые архитектурные решения (D00–D18 и Редакции 6–8) закреплены в [DECISIONS.md](DECISIONS.md). Текущие этапы работ (18–21) и незакрытые пункты из [реестра исследований](plan/research-backlog.md) ведутся в [плане работ](plan/README.md).
