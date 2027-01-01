# unidock — правила работы агента

`unidock` — предметно-нейтральное ядро для приёма, потокового разбора, локального OCR-каскада, адресации `address/1` и надёжного хранения документов в PostgreSQL 19; вся доменная логика выносится в подключаемые модули `extensions/<name>/`. Этот файл служит краткой картой устройства репозитория и обязательных инженерных правил для ИИ-агентов и разработчиков, чтобы не нарушать границы ядра, инварианты безопасности, контракты схем и гигиену кода.

1. **Нейтральное ядро и точность:**
   - В `crates/`, `bins/`, `adapters/`, `ops/`, `tools/`, `migrations/`, `benchmarks/` запрещён доменный и хост-хардкод; предметная логика живёт только в `extensions/<name>/` (импорт `extensions` из ядра запрещён).
   - В расчётах — только точный `Decimal` (без `float`), строгое различение `0`, `""`, `absent`, `gap` и привязка выводов к `address/1`.
2. **Архитектура и изоляция:**
   - Rust (`unidock`, песочницы `reader-worker` и `pdf-render-worker` под `seccomp` W^X + Landlock без БД, сети и ФС); production `.rs` файлы держать `<= 500` строк (ratchet в `tests/check_repo.py` + shrink-only бюджет `unsafe`, `#![forbid(unsafe_code)]` на чистых крейтах).
   - PostgreSQL 19 UTF-8 через Unix-сокет (без TCP); префиксы таблиц `lib_`/`wrk_`/`pol_`/`hst_`/`srch_`/`rev_`; опубликованные миграции неизменяемы. Новые файлы добавляйте в конец [описи миграций](migrations/pg19/SHA256SUMS). Для новой таблицы или крейта укажите статус и потребителя в [реестре](docs/reference/component-status.md).
   - Межпроектный контракт — только через Unix-сокет и закреплённые `v1`-схемы.
3. **Безопасность и дефолты (fail-closed):**
   - Офлайн по умолчанию; fail-closed при недоступности PDP или отставании журнала; `max_retries=0` и резерв до отправки.
   - Удержание данных `keep` (физическое удаление выключено); OCR и внешние агенты выключены до явной приёмки; строгая изоляция обучающих когорт по целым `family_id`.
   - Машинный вывод всегда остаётся в статусе `silver` до явного подтверждения человеком личной проверки конкретного файла (`gold_verified`).
4. **Чистота кода и контрактов:**
   - В `adapters/` и `tools/` чистый Python (без `.json`/`.sql`/`.lock` и `sys.path.insert`); модули держать связными (`<= 450–500` строк на файл), новые/рефакторимые функции — компактными (`<= 90` строк и `<= 12` ветвлений `if`; ratchet `COMPLEXITY_ALLOWLIST` покрывает и `extensions/`).
   - Все JSON Schema живут только в `schemas/` (+ `schemas/SHA256SUMS`); инлайновые JSON Schema в `.py` запрещены.
   - Внешние CLI/VLM-провайдеры вызываются только через единый конфигурируемый слой `adapters/providers/` (`AgentFacade` / `ToolsConfig`); прямые вызовы CLI-провайдеров и глобальные кэши моделей в обход `EngineRegistry` запрещены.
   - Без костылей и инлайновых эвристических лестниц: не хардкодить списки конкретных символов/глифов, строковые подстановки под единичные артефакты и магические пороги в процедурной логике — новые фильтры, зонды, триггеры и арбитры оформлять как типизированные плагины/реестры с `@dataclass(frozen=True)`-политиками и явным контрактом верификации (`verified` / `VerificationReceipt`).
   - В `adapters/ocr/` действует чистый ациклический DAG (устаревший `adapters/ocr/layout/` удалён; загрузка моделей через `ModelBundleLoader` / `ManifestOnnxRuntime`). Продуктовая логика OCR принадлежит `adapters/ocr/`, не `benchmarks/`; изменения wire-формата `local.observe()` обязаны оставаться совместимыми с `bins/unidock/src/ocr/` и `engines/ocr/method.lock`.
   - Предметные модули в `extensions/<name>/` строятся поверх `BaseDomainModule` / `ExecutionContext` / общих примитивов `adapters/extensions/`; ML-обучение в `tools/learning/` идёт через единый `TrainerRegistry` / `TrainingSpec v1` (`schemas/learning/v1/training-spec.json`) и `cohort_guard.py`.
   - Долгоживущее состояние обучения (когорты `cohorts/`, модели и по-семейные бэкапы `models/<family>/backups/`, датасеты `datasets/<family>/`, реестр `workspace/`, общие бэкапы `backups/`, перегенерируемый кэш `cache/`) живёт в отдельном корневом каталоге `learning/` (вне Git, переопределяется через `UNIDOCK_LEARNING_ROOT`) по контракту `schemas/learning/v1/` (`storage-layout.json`, `dataset-envelope.json`, `backup-manifest.json`, `datasets/*.json`); пересобираемое Python ML-окружение остаётся в `target/learning/env/` (`UNIDOCK_LEARNING_ENV`).
   - Временные файлы хоста — только в локальном `tmp/` через `ops/scratch.py` (`Scratch`), не в системном `/tmp`.
5. **Проверки и скиллы:**
   - Офлайн-проверки: `python3 -B -m tests.check_repo`, `python3 -B -m unittest tests.unit.test_package_boundary tests.unit.test_ci_contract tests.unit.test_deploy_security`, `python3 -B -m tools.security.check_spec_sync`, `python3 -B -m tools.security.sandbox_cga --require-binary --profile debug`, точечные `unittest` / `cargo clippy --locked --offline` / `cargo test --locked --offline`, полный прогон `./tests/verify.sh`.
   - Скиллы в `.agents/skills/`: `unidock-core-dev`, `unidock-extension-dev`, `unidock-reviewer`.
