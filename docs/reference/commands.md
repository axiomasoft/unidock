# Карта команд и временные файлы

[Документация](../README.md) · [Установка](../getting-started/installation.md) · [Пакетная обработка](../integration/batch.md) · [Бэклог](../../backlog/README.md)

Все команды выполняются из корня репозитория. Для Python-модулей используется запуск `python3 -Bm ИМЯ` (с немедленным выводом — `python3 -Bum ИМЯ`).

## Эксплуатация (`ops/`)

| Команда | Назначение |
|---|---|
| `./ops/build.sh` | Сборка образов `unidock/application:current` и `unidock/database:current` (другой тег задаётся через `FS_IMAGE_TAG`) |
| `python3 -B -m ops.demo` | Локальная демонстрация: запуск стенда, отправка `MIX-XLSX-001` и проверка F3 |
| `python3 -Bu -m ops.batch --directory /abs/path` | Пакетное чтение разрешённого каталога через D18 |
| `python3 -Bu -m benchmarks.corpus batch` | Пакетное чтение встроенного корпуса (71 вход) |
| `python3 -B -m ops.volumes save\|restore PROJECT BACKUP [--overlay PATH]... [--env-file PATH] [--no-images] [--standalone] [--witness-file PATH]` | Холодное резервное копирование (manifest v2: четыре тома, `witness` + `witness_sha256` и архивы образов `images/*.tar` для чистого узла; `--no-images` для legacy v1) и восстановление с проверкой SHA-256/`image_id` (включая `--standalone`) |
| `python3 -B -m ops.dr_check [--project PROJECT] [--overlay PATH]... [--env-file PATH] [--cold-restore BACKUP] [--witness-file PATH]` | DR-чеклист PostgreSQL 19 (`checksum_failures`, `pg_amcheck`, `verify-store`, `ready`, `observability/1`) и автономная проверка холодного восстановления |
| `python3 -B -m ops.seed --socket /path/to/pg [--with-extension PATH]` | Идемпотентное применение базовых сидов (`migrations/seeds/`) и опциональных `extensions/*/seed.sql` |
| `./engines/learning/setup_cpu_env.sh` | Идемпотентная установка изолированного CPU ML/TSR-окружения в `target/learning/env` (вне Git: `torch==2.6.0+cpu`, `openvino`, `onnxruntime`, `highspy`, `lightgbm`, `numpy`, `scipy`, `augraphy`, `albumentations`, `jsonschema`; затем `check-env`) |
| `python3 -B ops/scratch.py run\|status\|clean` | Изолированные временные каталоги в локальном `tmp/` |

## Проверка и регрессия

| Команда | Что проверяет |
|---|---|
| `./tests/verify.sh` | Полный офлайн-прогон ядра: структура, решения, схемы, Rust fmt/clippy/tests, БД и сценарии PostgreSQL 19 |
| `python3 -B -m ops.doctor [--json] [--strict] [--env-dir PATH]` | Read-only диагностика хоста (`unidock-doctor/1`): тулчейн (`python3`, `rustc`, `cargo`, `bwrap`, `docker`, `uv`), бинарники воркеров/Tesseract/Studio, CPU ML/TSR-рантайм (`target/learning/env`: `numpy`, `scipy`, `onnxruntime`, `highspy` MILP, `lightgbm`, `openvino`, `torch`, `rapidocr_onnxruntime`, 47/47 пинов), 71 слепок, 5 000+ синтетики, fail-closed `tools.example.json` и чистота `tmp/` |
| `python3 -B -m tests.check_repo` | Индекс `backlog/`, гигиена `docs/` и чистота пакетов, изоляция `apps/client/`, лимит `<= 500` строк на production `.rs` и shrink-only бюджет `unsafe`, отсутствие запрещённых каталогов/файлов (вкл. `DECISIONS.md`), реестр таблиц и крейтов, базовые схемы и `SHA256SUMS` (вкл. `corpus/snapshots/` и `engines/*/`), ссылки |
| `python3 -B -m unittest discover -s tests -p 'test_*.py'` | Все модульные Python-тесты |
| `python3 -Bu -m tests.verify.verify_docker` | Сквозная проверка автономного и хост-режима Docker Compose |
| `python3 -Bu -m tests.verify.verify_host_read` | Проверка `host.read` двумя независимыми клиентами |
| `python3 -Bu -m tests.verify.verify_host_sdk` | Проверка клиентского SDK хоста против Docker Compose |
| `python3 -Bu -m tests.verify.verify_retention_dr` | Натурная репетиция `E14` (`keep`, `E06`, несколько владельцев, `save/restore`, `ops/dr_check.py`) |
| `python3 -Bu -m tests.verify.verify_gpu_hybrid [--live-gpu]` | Диагностика GPU, `ToolsConfig`, fallback `gpu_unavailable` и loopback/live аттестация `vlm-gpu` (устаревший `DeepSeek-OCR-2` выключен) |
| `python3 -Bu -m tests.verify.verify_https_providers [--live --provider ...]` | Офлайн-проверка HTTPS-провайдеров (`E08`: local TLS, `store=false`, `max_retries=0`, `USD-8`) или opt-in live запуск |
| `python3 -B -m tools.eval.acceptance {validate-manifest,check-annotations,promote-archive,evaluate-gates,check-mutations,meta-eval}` | Готовый CLI приёмки `D15` (без генерации синтетической выборки или разметки людей) |
| `python3 -B -m tools.chaos_gen --profile ci-daily --count 200 --verify-only` | Доменно-нейтральный 12-осевой хаос-генератор с проверкой обратного warp `< 0.00051 pt` |
| `python3 -B -m tools.eval.emit_passport` | Формирование `release-quality-passport/1` |
| `python3 -B -m tools.learning {init-layout,check-layout,list-models,check-env,check-gold,generate-synthetic,init-dev-cohort,export-dev-bundle,export,train,evaluate,revoke,cycle,backup}` | Управление выделенным хранилищем `learning/` (`UNIDOCK_LEARNING_ROOT`), двухконтурное обучение через `TrainerRegistry`/`TrainingSpec v1`, перегенерируемая синтетика (`learning/cache/synthetic`), изолированная когорта `development` (`learning/cohorts/development`), `check-gold`, `Exact Unlearning` и переносимые бэкапы (`backup create [--model-family F] [--include-cache]`) в `learning/backups/` или `learning/models/<family>/backups/` |
| `python3 -Bu -m benchmarks.corpus verify` | Подготовка и двойной прогон 71 входа корпуса (выходной путь передаётся в `benchmarks.corpus.regression`) |
| `python3 -B -m benchmarks.corpus.regression "$REPORT"` | Сверка прогона с [контрольным baseline](../../benchmarks/baseline/regression.json) (другой файл задаётся через `--baseline`) |

## Сверка эталонов, Desktop GUI и матрица провайдеров

| Команда | Назначение |
|---|---|
| `./ops/studio.sh [--reviewer NAME] [--port PORT] [--check]` | Однокомандный запуск unidock Studio на Linux (использует локальный `tmp/` через `ops/scratch.py`, поднимает `adapters.host.review` на loopback, запускает release-бинарник `apps/client/target/release/unidock-client`, останавливает сервер при выходе) |
| `python3 -B -m adapters.host.review --port 8765 [--unix-socket PATH]` | Локальный сервер нейтральных API `/v1/review/*` и `/v1/control/*` (вкл. `GET /v1/review/documents/{id}/original` и рендер `150/200/300 DPI`; переопределения профилей пишутся в `target/runtime/tools-active.json`, шаблон `deploy/tools.example.json` не изменяется) |
| `python3 -B -m adapters.host.review --check` | Проверка целостности архива слепков для Review API (`total`, `approved`) |
| `cd apps/client && cargo build --release` | Сборка release-бинарника desktop GUI-клиента (`cpui`; проверка: `cargo fmt --check`, `cargo clippy --all-targets -- -D warnings`, `cargo test`) |
| `python3 -B -m benchmarks.corpus.synthesize {build,verify,audit,approve}` | Сборка, проверка 71 слепка `corpus/snapshots/`, аудит локального синтеза (`target/reports/corpus-synthesis-audit.json`) и ручное подтверждение `silver → gold_verified` человеком |
| `python3 -B -m benchmarks.ocr.matrix --dry-run [--gold-only \| --allow-silver-preview] [--run-eval]` | Матрица комбинаций `local_ocr × agent_profile` (по умолчанию закрыта гейтом `gold_verified`, с проверкой семейств `D15`) |

## CI (GitHub Actions)

Пайплайны описаны модульно в `.github/workflows/`: оркестратор [ci.yml](../../.github/workflows/ci.yml) вызывает reusable-воркфлоу [ci-hygiene-python.yml](../../.github/workflows/ci-hygiene-python.yml), [ci-rust.yml](../../.github/workflows/ci-rust.yml), [ci-ops-security.yml](../../.github/workflows/ci-ops-security.yml) и [ci-heavy.yml](../../.github/workflows/ci-heavy.yml), а ручной глубокий контур вынесен в [deep-checks.yml](../../.github/workflows/deep-checks.yml) (общие действия — в `.github/actions/`: `setup-unidock`, `install-pinned-bin`, `check-clean`, `setup-cargo-deny`, `setup-rustsec-db`, `run-suite`, `collect-diagnostics`).

- **Preflight и инварианты CI (`ci.yml`):** `preflight` (`actionlint` в закреплённом образе, `zizmor` по [.github/zizmor.yml](../../.github/zizmor.yml), `tests.unit.test_ci_contract`), полная фиксация всех внешних `uses:` на 40-символьных SHA, `permissions: { contents: read }`, отсутствие `continue-on-error`, cron-расписаний и update-ботов.
- **Быстрый контур (`ci-hygiene-python.yml`, `ci-rust.yml`, `ci-ops-security.yml` — каждый PR/push/release):** `changes` → `hygiene` (`check_repo`, `test_package_boundary`, `test_deploy_security`, `check_spec_sync`, `SHA256SUMS`, append-only миграции `pg19`, `sqlfluff`), `python-quality` (`ruff` lint/format/`TID251`, `mypy`), `rust-lint` (`fmt`, `clippy`, `rustdoc -D warnings`, `cargo-machete crates bins`), `rust-test` (`check-readers.sh`, `libarchive.so.13`, feature-matrix, `llvm-cov`), `rust-client` (`apps/client` fmt/clippy/test/release с кэшем Cargo/`target/`), `shell-and-containers` (`shellcheck`, `hadolint`, `compose config`, `Dockerfile.bridge`), `extraction` (физическое извлечение текста по `corpus/archive` + `combat_limits`), `python` (`3.11`/`3.12` + coverage XML + chaos/mutations/meta-eval + `list-models`), `docs` (VitePress), `supply-chain` (изоляция `reader-worker`/`pdf-render-worker` через `sandbox_cga`, fail-closed `tools.security.audit` с `advisory_db_scanned`, `cargo-deny` на root и `apps/client` из кэша, `pip-audit`, `gitleaks`, CycloneDX SBOM).
- **Тяжёлый контур (`ci-heavy.yml` — `main`, `merge_group`, `release`, `workflow_dispatch` с `scope=full`, метка `ci:full`, либо `vars.UNIDOCK_HEAVY_ON_PR=true`):** `verify-full` (`./tests/verify.sh` + `domain_extensions`, `search_ru_num`, `zstd_blocks`, `ir_evolution`) и `docker-e2e` (`./ops/build.sh`, `trivy image`, `verify_docker`, `benchmarks.corpus verify`). При падении вызывается `collect-diagnostics`.
- **Единый гейт branch protection:** `ci-ok`.
- **Ручной глубокий контур `deep-checks.yml` (строго `workflow_dispatch`, без cron):** `functional` (`verify-integration`, `verify-migration`, `verify-search`, `verify-eval` с `benchmark.sql`), `performance` (`verify-storage`, `combat_limits`, `table_audit`, `d15-stats`), `load` (`db_throughput`, `retention_dr`/EXP-1, `queue_observability`, `benchmarks.corpus batch`), `extraction` (`physical` с `office,pdf`, `verify_host_read`, `verify_host_sdk`), `rust-advisories` (свежая RustSec `advisory-db` + `tools.security.audit` + `cargo-deny`) и формальная/UB-верификация (`quint`, `kani`, `miri`).
- **Переменные репозитория:** `UNIDOCK_HEAVY_ON_PR`, `UNIDOCK_HEAVY_RUNNER`, `UNIDOCK_PERF_RUNNER` (прежние soft-warning обходы `UNIDOCK_DENY_ENFORCED` и `UNIDOCK_RUFF_ENFORCED` удалены).

## Временные файлы

- Для временных файлов на хосте используйте **только локальный `tmp/`**, не пишите в общий `/tmp`.
- Разовые команды запускайте через `python3 -B ops/scratch.py run КОМАНДА АРГУМЕНТЫ`. Для группы команд передайте `bash -c` и используйте выделенный `$TMPDIR`. Завершайте дочерние процессы до выхода.
- В Python используйте `with Scratch() as work:` из `ops.scratch`.
- Скрипты сборки и стендов подключают обёртку сами.
- В начале и конце работы выполняйте `python3 -B ops/scratch.py status`. После прерывания уберите осиротевшие каталоги командой `python3 -B ops/scratch.py clean` и повторите проверку. Активные, чужие каталоги и общие кэши не удаляются.
- Разовые и сессионные отчёты сохраняйте в `target/reports/`, закрытые прогоны корпуса — в `corpus/runs/`, сборки — в `target/`. Все три каталога исключены из Git.
