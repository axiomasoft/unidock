# Схемы и миграции

[Документация](../README.md) · [Архитектура](../architecture/overview.md) · [API хоста](../integration/host-api.md) · [Действующие решения](../../DECISIONS.md)

Все поставляемые JSON Schema перечислены в [schemas/SHA256SUMS](../../schemas/SHA256SUMS) и проверяются на этапе сборки (`ops/build.sh`) и в `./tests/verify.sh`.

## JSON Schema

### Протокол хоста (`schemas/host/v1/`, D18)

| Схема | Назначение |
|---|---|
| [schemas/host/v1/host-ingest.json](../../schemas/host/v1/host-ingest.json) | Запрос `host.ingest` и `host.status` с происхождением, цепочкой вхождения и ACL |
| [schemas/host/v1/host-response.json](../../schemas/host/v1/host-response.json) | Квитанция приёма и ответа статуса |
| [schemas/host/v1/host-read.json](../../schemas/host/v1/host-read.json) | Запрос и ответы `host.read` (`pending`, `failed`, `page`, `item`) |
| [schemas/host/v1/feedback.json](../../schemas/host/v1/feedback.json) | Регистрация исправления (G14–G17) |
| [schemas/host/v1/evaluation-v1.json](../../schemas/host/v1/evaluation-v1.json) | Независимый обмен для оценки качества |
| [schemas/host/v1/telemetry-v1.json](../../schemas/host/v1/telemetry-v1.json) | Агрегированная телеметрия эффективности хоста (`host-telemetry/1`) |

Четыре базовых контракта (`host-ingest.json`, `host-response.json`, `host-read.json`, `address.json`) дополнительно закреплены контрольными суммами в [tests/unit/test_package_boundary.py](../../tests/unit/test_package_boundary.py).

### События, адреса, OCR и оценка

- **`schemas/v1/`**: `ack.json`, `address.json`, `answer.json`, `block.json`, `candidate.json`, `cell.json`, `envelope.json`, `gap.json`, `inventory.json`, `local-answer.json`, `receipt.json`, `response.json`, `task.json`, `transform.json`.
- **`schemas/v2/`**: [event.json](../../schemas/v2/event.json) — актуальное событие публикации и доставки (для новых публикаций используется только v2).
- **`schemas/reader/v1/`**: `probe.json`, `selection.json`, `stream.json` — контракт взаимодействия с изолированным `reader-worker`.
- **`schemas/ocr/v1/`**: [observation.json](../../schemas/ocr/v1/observation.json) — формат наблюдений OCR-слоя.
- **`schemas/eval/`**: [protocol.json](../../schemas/eval/protocol.json) (машиночитаемый протокол D15) и [reference-snapshot-v1.json](../../schemas/eval/reference-snapshot-v1.json) (формат полных эталонных слепков страниц для `silver → gold` и двухуровневого компаратора).

## Миграции PostgreSQL 19

Файлы находятся в [migrations/pg19/](../../migrations/pg19/), порядок и целостность закреплены в [migrations/pg19/SHA256SUMS](../../migrations/pg19/SHA256SUMS).

| № | Файл | Содержание |
|---|---|---|
| 001 | `001_lib.sql` | Домены (`ident`, `digest`), 19 таблиц `lib_*` (включая `lib_tenant_blob`) и базовые помощники (`demand`, `protect`, `guard`, `path_ok`) |
| 002 | `002_wrk.sql` | Домен `units` и 17 таблиц `wrk_*` (выполнение, биллинг, доставка событий с `quality.changed`, `UNLOGGED` `wrk_ocr_staging`) |
| 003 | `003_pol.sql` | 10 таблиц `pol_*`, триггеры политик, удержаний, D12 (`pol_extension_registration`, `pol_history`, `rollback_policy`), `invalid_output` и `readable` |
| 004 | `004_hst.sql` | 2 таблицы `hst_*`, view `host_refs` и `SECURITY DEFINER`-функции D18 (`host_status`, `receive_bound`) |
| 005 | `005_srch.sql` | 10 таблиц `srch_*`, `ru_unaccent`, `pg_trgm`/`trgm_key`, `srch_observation_number` (`NOT VALID` → `VALIDATE CONSTRAINT`), секционированный staging `srch_entry_stage` и `start_scan` |
| 006 | `006_rev.sql` | 6 таблиц `rev_*` (исправления, допуски, происхождение обучения) и view `eligible_amendment` |
| 007 | `007_library_tx.sql` | Триггеры неизменяемости и транзакционные функции библиотеки и аренды заданий |
| 008 | `008_analysis_tx.sql` | Транзакции анализа, биллинга, наблюдений и шагов обхода описи |
| 009 | `009_operations.sql` | Служебные операции, квоты, сборка просроченных аренд и явные права RBAC |
| 010 | `010_pending_read.sql` | Представление `fs.pending_read` для очереди чтения |

Вспомогательные скрипты первичной установки и проверки лежат в `migrations/install/`: `database.sql`, `history.sql`, `permissions.sql`, `validate.sql`.

### Сиды (`migrations/seeds/` и `extensions/*/seed.sql`)

Идемпотентные сиды отделены от DDL-миграций и от предметной логики ядра:

- `migrations/seeds/001_policy_baseline.sql` — предметно-нейтральная базовая запись `pol_version`.
- `extensions/estimates/seed.sql` и `extensions/tz/seed.sql` — регистрация D12-расширений внутри соответствующих независимых модулей `extensions/`.
- Применение выполняется раннером `python3 -B -m ops.seed --socket /path/to/pg [--with-extension extensions/estimates --with-extension extensions/tz]`.

### SQL получателя

- [migrations/consumer/inbox.sql](../../migrations/consumer/inbox.sql) — эталонная транзакция фиксации входящего события v2 и эффекта на стороне получателя (D08).
- `migrations/consumer/revise.sql` — проверка и применение пересмотра (встраивается при компиляции в `crates/pg/src/catalog/delivery.rs`).

## Правила версионирования и совместимости

1. Существующие файлы миграций `001..010` неизменяемы; любое изменение схемы БД добавляется новым файлом `NNN_name.sql` без внешней транзакции и команд `psql`, с добавлением строки SHA-256 в конец `migrations/pg19/SHA256SUMS`.
2. Несовместимое изменение контракта хоста требует новой версии схемы и параллельного окна перехода с тестом отката.
3. Изменение любого JSON из `schemas/SHA256SUMS` требует обновления описи и проверки совместимости старого клиента.
4. Переход на новый формат блоков (например, `zstd1` по D03) обязан сохранять чтение всех прежних адресов.
