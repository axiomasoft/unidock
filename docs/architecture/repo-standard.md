# Стандарт структуры репозитория

[Документация](../README.md) · [Обзор архитектуры](overview.md) · [Схемы и миграции](../reference/schemas.md) · [Команды](../reference/commands.md)

Репозиторий хранит **только актуальное состояние** продукта, проверок и открытых задач. История закрытых этапов и экспериментов хранится в Git — архивные примечания, старые каталоги этапов и неиспользуемые прототипы в рабочем дереве не держатся.

## Верхнеуровневые каталоги

| Каталог | Назначение | Что запрещено |
|---|---|---|
| `crates/`, `bins/` | Rust workspace (`unidock`, `reader-worker`, `pdf-render-worker` и 9 библиотек ядра, вкл. `doc-geom`, `verifier-core`) | Ссылки на `extensions/`, `integrations/`, `plan/`, `experiments/` |
| `apps/` | Изолированные desktop GUI-клиенты (например, `apps/client/` — отдельный Cargo-workspace на `cpui`, работающий строго через `/v1/review/*` и `/v1/control/*` по loopback HTTP или Unix-сокету) | Включение в корневой `Cargo.toml`, прямой доступ к PG19 (`sqlx`/`postgres`), ссылки на `extensions/`, доменный хардкод и обход `human_verified` |
| `migrations/` | DDL-миграции PostgreSQL 19 (`pg19/001..014`), скрипты установки (`install/`), базовые сиды (`seeds/`) и эталонный SQL получателя (`consumer/`) | Предметные сиды и хардкод доменов |
| `schemas/` | **Единственный источник истины** для JSON Schema и протокольных JSON (`v1/`, `host/v1/`, `reader/v1/`, `ocr/v1/`, `ocr/v2/`, `eval/v1/`, `domain-module/v2/`) + `SHA256SUMS` | Исполняемый код |
| `adapters/` | Чистые Python-пакеты адаптеров (`common/`, `host/`, `batch/`, `extensions/`, `ocr/`, `providers/`, `wire.py`). Внутри `adapters/ocr/` действует ациклический DAG: `contracts` → `engines` → `geometry` → `detection` → `verification`/`verifier` → `arbitration` → `pipeline` → `assembly` → `cascade` → `service` (legacy `layout/` — совместимый sink). | Файлы `.json`, `.sql`, `.lock`, импорты из `benchmarks/`, `tests/`, `extensions/`, `tools/`, прямые `InferenceSession(` вне `adapters/common/onnx_factory.py`, глобальные кэши моделей |
| `extensions/` | Автономные предметные модули D12 (`estimates/`, `tz/`, `procurement_reconcile/`) со своими `schema.json`, `model.json`, `seed.sql` и `ruff.toml` (`TID251` + `sys.addaudithook`) | Импорт из ядра, межмодульные импорты и зашитые предметные регулярные выражения |
| `engines/` | Закреплённые манифесты, lock-файлы, зависимости и скрипты подготовки движков (`tesseract/`, `ocr/`, `geometry/`, `tsr/`, `stitching/`, `paddle-ocr/`, `learning/`, `math-solver/`, `vlm-gpu/`, legacy `deepseek-ocr/`) | Исходники внешних движков, веса моделей, архивные примечания |
| `specs/` | Формальные спецификации Quint (`core_safety.qnt`, `core_safety.cfg`, `fault_profiles.json`, `itf/`) | Код продукта |
| `deploy/`, `ops/` | Docker Compose, Dockerfile, профили `deploy/profiles/`, демо-конфиги (`demo-paths.json`) и скрипты эксплуатации (`build.sh`, `batch.py`, `volumes.py`, `seed.py`, `scratch.py`, `dr_check.py`, `supervisor/`) | Зависимость от `benchmarks/`, `tests/`, `extensions/`, `tools/` |
| `tools/` | Чистые Python-инструменты оценки, хаос-генерации и обучения (`chaos_gen/`, `eval/`, `learning/`, `security/`, `audit_stitching_deps.py`, `progress.py`) | Файлы `.json`, `.sql`, `.lock` (схемы и протоколы лежат в `schemas/`), доменный/хост-хардкод и перенос констант из `extensions/` |
| `benchmarks/` | Стенды локального корпуса, регрессия (`corpus/`, `office/`, `ocr/`, `storage/`), SQL замеров (`sql/`) и контрольный срез (`baseline/` + `SHA256SUMS`) | Импорт из `tests/` или `extensions/`, новый доменный/хост-хардкод (сметные заголовки, поля, регулярные выражения; правила передаются снаружи) |
| `tests/` | Автопроверки (`check_repo.py`, `verify*.sh`, `cluster.sh`), юнит-тесты (`unit/`), живые верификаторы (`verify/`), `integration/` (вкл. `sql/`), `migration/`, `shadow/`, `fixtures/` | Номера этапов в именах тестов (`test_stage*.py`) |
| `docs/` | Актуальная документация VitePress (`index.md`, `README.md` и 5 тематических разделов), включая все архитектурные решения `D00–D18` | Централизованный `DECISIONS.md`, заметки сессий, промпты, номера этапов в именах файлов, лишние `.md` в корне `docs/` |
| `backlog/` | Открытые задачи: `backlog/README.md` (индекс) + папки `backlog/{slug}/README.md` | Закрытый мусор без чеклиста |
| `corpus/` | Регрессионный архив (`archive/` и сжатые эталоны `snapshots/` + `SHA256SUMS` в Git; `unpacked/` и `runs/` вне Git) | — |
| `.github/` | Пайплайны CI (`workflows/{ci,deep-checks}.yml`), конфиг `zizmor.yml` и общие composite-actions (`actions/`) | Код продукта, доменные данные, cron-расписания и update-боты |

## Правила именования и чистоты

1. **Никаких номеров этапов** в именах новых файлов и модулей (миграции имеют порядковый номер `NNN_name.sql`, тесты и инструменты называются по предмету: `test_release_gates.py`, `benchmark.sql`).
2. **Разделение кода и данных:** JSON Schema живут только в `schemas/`, SQL — в `migrations/`, `benchmarks/sql/`, `tests/integration/sql/` или `extensions/*/seed.sql`, lock-файлы движков — в `engines/`.
3. **Запрещённые корневые каталоги и файлы:** `reports/`, `integrations/`, `research/`, `plan/`, `experiments/`, `examples/`, `engines/darkline/`, а также централизованный корневой `DECISIONS.md` (решения `D00–D18` ведутся в тематических разделах `docs/`). Разовые отчёты пишутся в `target/reports/` (вне Git), временные файлы — только в `tmp/` через `ops/scratch.py`.
4. **Стандарт задачи в `backlog/{task}/`:**
   - имя каталога — `kebab-case` (`[a-z0-9-]+`);
   - обязательный файл `backlog/{task}/README.md` начинается с заголовка `# ...` и содержит цель, контекст, критерии приёмки и чеклист `- [ ]`;
   - каждая папка задачи зарегистрирована в таблице `backlog/README.md`;
   - опциональные дополнительные файлы допускаются внутри папки задачи при необходимости.

## Автоматическая проверка

Инварианты этого стандарта проверяются в офлайн-режиме при каждом запуске `./tests/verify.sh`:

- `python3 -B -m tests.check_repo` — индекс `backlog/`, отсутствие запрещённых каталогов/файлов (включая централизованный `DECISIONS.md`) и смешанных `.json`/`.sql`/`.lock` в `adapters/` и `tools/`, изоляция `apps/client/` (отдельный Cargo-workspace без PG19 и доменных утечек), чистота корня `docs/`, отсутствие `test_stage*`, наличие и целостность 19 базовых схем и полного манифеста `schemas/SHA256SUMS`, валидность `SHA256SUMS` (`benchmarks/baseline/`, `migrations/pg19/`, `schemas/`, `corpus/snapshots/`, `engines/*/`) и всех локальных Markdown-ссылок и якорей.
- `python3 -B -m unittest tests.unit.test_package_boundary` — неизменность контрольных сумм D18 v1, отсутствие `sys.path.insert`, инвертированных импортов, доменных утечек и 7 архитектурных ворот из `tests/unit/test_package_boundary_ocr.py` (полнота `engines/ocr/method.lock`, ациклический DAG `adapters/ocr/`, запрет кросс-пакетных приватных импортов и транспортов вне `adapters/providers/`, запрет `target/e05`/`agy-cache` и зашитых наборов единиц, единственная фабрика `onnx_factory.py` без глобальных кэшей моделей, ratchet сложности функций).
