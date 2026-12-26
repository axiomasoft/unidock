# Устранение блокеров и пробелов контракта интеграции внешнего хоста (`host-integration-protocol-hardening`)

- **Позиция:** Задача 17 (Сессия 2 — интеграция внешнего хоста: протокол, SDK, развёртывание)
- **Зависит от:** —
- **Разблокирует:** `estimates-extension-parity`, промышленный запуск внешнего хоста в режиме `shadow`/`primary`
- **Связанная документация:** [API хоста](../../docs/integration/host-api.md) · [Интеграция хоста](../../docs/integration/host-integration.md) · [Установка](../../docs/getting-started/installation.md) · [Предметные модули](../../docs/architecture/domain-modules.md) · [Сводка готовности](../../docs/reference/readiness.md)

## Цель

Устранить подтверждённые по коду (`HEAD e4df924` / аудит от `f9daa7d`) дефекты, расхождения документации и эксплуатационные ограничения межпроектного контракта `D18` (`/unidock serve`, Python SDK, `snapshot_bridge`, Compose-оверлеи, DR-скрипты и упаковка пакета), чтобы внешний хост мог подключаться к `unidock` без обходных костылей.

## Контекст

При интеграции внешнего хоста (не-Python runtime через sidecar-мост) выявлены 14 конкретных расхождений между документацией, эталонными манифестами и фактическим поведением Rust-ядра и Python-адаптеров. Временные обходы реализованы на стороне хоста; настоящая задача фиксирует исправления внутри `unidock`, сохраняя полную нейтральность ядра (без хост- и доменного хардкода).

## Объём работ

### P0 — блокеры подключения внешнего хоста

1. **Единый лимит размера входного файла (`12 МиБ` vs `16 МиБ`).**
   - `crates/model/src/lib.rs:12` задаёт `MAX = 12 << 20` (`12_582_912`), используется в `host.rs:64,191`, `peer.rs:77`, `settings.rs:53`. Константа `MAX_ORIGINAL = 16 << 20` через `host.ingest` недостижима.
   - `docs/getting-started/installation.md:44` указывает `16 МиБ`.
   - Выровнять документацию под `12 МиБ` либо осознанно поднять `MAX` после стресс-теста `reader-worker` и обновить схемы/манифесты.

2. **Handshake-баг в `UnixSocketTransport` (`adapters/host/sdk/unix_transport.py:25,66`).**
   - По умолчанию отправляется `max_bytes = 16 << 20`, тогда как Rust `host::hello()` проверяет строгое побайтовое равенство с `12 << 20` и закрывает сокет с `Error::BadSchema`.
   - Исправить дефолт `_MAX_INGEST_BYTES = 12 << 20` (или синхронизировать с общим значением из п. 1) и добавить интеграционный тест с реальным `/unidock serve`.

3. **Ограничение синтаксиса `acl` (запрещено двоеточие `:`).**
   - `schemas/host/v1/host-ingest.json:88-112` и `crates/model/src/lib.rs:25-29,90` проверяют `^[A-Za-z0-9_-]{1,160}$`; значения вида `prefix:id` отклоняются с `BadSchema`.
   - Явно задокументировать допустимый алфавит и примеры префиксов (например, `namespace_*`) в `deploy/host.env.example` и [docs/integration/host-api.md](../../docs/integration/host-api.md).

4. **Конфликт имени сервиса `app` и относительные пути при подключении Compose.**
   - `deploy/compose.yaml:79` определяет сервис с общим именем `app` (конфликтует при `include:` в сторонний `docker-compose.yml`), а `deploy/embed.yaml` опирается на относительный путь `./tools.example.json`.
   - Подготовить официальный standalone/prefixed embed-профиль без конфликта имени `app` и с явным параметризованным путём к `tools.json`.

5. **Отсутствие официального read-only bridge-образа для не-Python хостов.**
   - `sender` в `deploy/embed.yaml` собирается из `FROM scratch` (`deploy/Dockerfile:7-17`, без Python/shell, `network_mode: none`, `pids_limit: 8`) и не может выполнять роль sidecar-моста для хостов на PHP/Go/JVM и др.
   - Предоставить документированный read-only Python bridge/worker профиль (или минимальный протокольный контейнер) без секретов и с `:ro`-монтированием `/ipc`.

6. **Неатомарность отзыва (`/unidock revoke` ↔ `/unidock reconcile`).**
   - `bins/unidock/src/service/state.rs:116-119,212-235`: после `/unidock revoke` epoch `/authority/denials` опережает `/journal`, и `app` переходит в fail-closed (`Error::Journal`) для всех запросов до ручного вызова `/unidock reconcile`. Защищённого D18-сокета для отзыва нет.
   - Реализовать атомарную команду (или защищённый контрольный RPC) отзыва с автоматической реконсиляцией барьера и покрыть тестом доступность `app` для остальных документов.

### P1 — SDK, мост `snapshot_bridge`, пропускная способность, упаковка

7. **`UnidockBinaryTransport` требует записываемый `<unidock_root>/tmp`.**
   - `adapters/host/sdk/unix_transport.py:213` вызывает `ops/scratch.py` (`Scratch`), требующий перезаписываемый каталог `<unidock_root>/tmp` с `uid == getuid()` и `mode == 0o700`, что ломает работу в read-only контейнере.
   - Добавить явную настройку `scratch_dir` либо потоковый режим без записи в дерево пакета.

8. **Разделение env-переменных Rust-ядра и Python-оркестратора.**
   - `FS_TOOLS_CONFIG`, `FS_DISABLED_TOOLS`, `FS_TOOL_*` игнорируются Rust-бинарником `/unidock` (он читает только `FS_RUNTIME`, `FS_LOCAL`, `FS_HOST`, `FS_POLICY_MODE`, `FS_ALLOWED_ACLS`, `FS_ALLOWED_PATHS`).
   - Явно разделить и задокументировать оба набора переменных в `deploy/host.env.example` и `deploy/embed.yaml`.

9. **Потери данных и координат в `adapters/extensions/snapshot_bridge.py`.**
   - Лист табличного файла сворачивается в один `DomainBlock(role="table")` с `address = first_addr` — теряются построчные `address/1` и физические номера строк.
   - Скрытые строки/колонки (`visibility.row`/`col`) отбрасываются вместо сохранения с явным флагом `visibility`.
   - Сегментированные записи `selector.kind == "segment"` (> 1 МиБ) не склеиваются.
   - Таблицы `docx` не реконструируются (`adapters/host/projections/docx_tables.py` не подключён).
   - Устранить все 4 потери, сохранив нейтральность ядра и обратную совместимость `v1`.

10. **Однопоточный `serve()` и короткий дефолт ожидания `pending`.**
    - `bins/unidock/src/main.rs:4` использует `current_thread`, `listen` backlog `8`, таймаут сокета `5с`, дедлайн `30с`; `drain()` разбирает 1 снапшот за раз.
    - В `HostClient.read_all` дефолт ожидания `pending` — `2.4с` (`24 * 0.1`).
    - Задокументировать пропускную способность/бэклог и увеличить (или параметризовать) дефолтный таймаут ожидания `pending`.

11. **Неполный `pyproject.toml`.**
    - `pyproject.toml:8`: `include = ["adapters*", "ops*", "tools*", "benchmarks*"]` — отсутствует `extensions*`, не объявлена секция `[project.dependencies]` (`jsonschema==4.26.0`).
    - Включить `extensions*` в сборку (или явно выделить отдельный пакет/extra) и зафиксировать зависимость `jsonschema==4.26.0`.

### P2 — эксплуатация, DR и документация

12. **Поддержка overlay/env-file и автономного восстановления в `ops/volumes.py` и `ops/dr_check.py`.**
    - Сейчас оба скрипта вызывают `docker compose -f deploy/compose.yaml` без `embed.yaml` и `--env-file`; команда `restore` требует живого исходного проекта `source` для сверки свидетеля.
    - Добавить параметры `--overlay`/`--env-file` и автономный сценарий холодного восстановления.

13. **Единообразие описания кодов ошибок D18 и списка форматов.**
    - На проводе D18 смешан регистр: `requires_expansion`, `encrypted`, `ambiguous`, `unsupported` (`snake_case`) и `BadSchema`, `Denied`, `Limit`, `Conflict`, `Corrupt`, `UnknownCommit`, `Unavailable` (`PascalCase`). Зафиксировать таблицу кодов в [docs/integration/host-api.md](../../docs/integration/host-api.md).
    - Отразить в документации все 11 фактических цифровых форматов `crates/reader-api/src/lib.rs` (включая `xlsm` и `rtf`).

14. **Актуализация документации и контракта обучающих когорт.**
    - Явно задокументировать в [docs/architecture/domain-modules.md](../../docs/architecture/domain-modules.md) ограничение `guard_domain_training_cohort` (`adapters/extensions/base.py:18`): в `train_examples` допускаются только `train|synthetic|development`, а `validation` передаётся строго в `val_examples`.
    - Исправить версию модуля в `docs/architecture/domain-modules.md:60` (`2.1.0` → `2.2.0`).
    - Убрать упоминание нереализованного типа кадра `5` (отмена) в `docs/integration/host-api.md:55` (либо реализовать его в протоколе).

## Критерии приёмки

- `UnixSocketTransport` по умолчанию проходит handshake с живым `/unidock serve`, принимая файлы `<= 12 МиБ` (или согласованного `MAX`) и отклоняя превышение.
- Отзыв документа выполняется атомарно с реконсиляцией барьера и не блокирует обслуживание остальных документов.
- `snapshot_bridge.py` сохраняет построчные `address/1`, физические номера строк, флаги видимости скрытых строк/колонок, склеивает `segment`-записи > 1 МиБ и восстанавливает таблицы `docx`.
- Внешний Compose-проект может подключать `unidock` без конфликта имени сервиса `app` и работать с read-only контейнером без записи в `<unidock_root>/tmp`.
- Пройдены офлайн-проверки `python3 -B -m tests.check_repo`, `python3 -B -m unittest tests.unit.test_package_boundary`, затронутые Rust/Python-тесты и интеграционный тест с живым `/unidock serve`.

## Чеклист

- [ ] Согласовать и выровнять лимит входного файла (`12 МиБ` vs `16 МиБ`) в коде, схемах и `docs/getting-started/installation.md`.
- [ ] Исправить дефолт `max_bytes` в `adapters/host/sdk/unix_transport.py` и добавить интеграционный тест handshake с `/unidock serve`.
- [ ] Задокументировать алфавит `acl` (`^[A-Za-z0-9_-]{1,160}$`, без `:`) в `deploy/host.env.example` и `docs/integration/host-api.md`.
- [ ] Подготовить standalone/prefixed embed Compose-профиль без конфликта имени сервиса `app` и с явным путём к `tools.json`.
- [ ] Предоставить документированный read-only Python bridge-профиль/образ для не-Python хостов (без секретов, `:ro`-монтирование `/ipc`).
- [ ] Реализовать атомарный отзыв `revoke` + `reconcile` (CLI и/или защищённый контрольный RPC) и покрыть тестом.
- [ ] Добавить `scratch_dir` или потоковый режим в `UnidockBinaryTransport` для read-only контейнеров.
- [ ] Разделить env-переменные Rust-ядра и Python-оркестратора в `deploy/host.env.example` и `deploy/embed.yaml`.
- [ ] Исправить `adapters/extensions/snapshot_bridge.py`: построчные `address/1`, физические номера строк, флаг `visibility`, склейка `segment` (> 1 МиБ), подключение `docx_tables.py`.
- [ ] Задокументировать однопоточный `serve()`/бэклог и поднять (или параметризовать) дефолт ожидания `pending` в `HostClient.read_all`.
- [ ] Дополнить `pyproject.toml` пакетом `extensions*` (или выделить extra/пакет) и зависимостью `jsonschema==4.26.0`.
- [ ] Добавить `--overlay`/`--env-file` и автономный режим холодного восстановления в `ops/volumes.py` и `ops/dr_check.py`.
- [ ] Зафиксировать в `docs/integration/host-api.md` таблицу кодов ошибок D18 (с учётом смешанного регистра) и все 11 поддерживаемых цифровых форматов (`xlsm`, `rtf`).
- [ ] Актуализировать `docs/architecture/domain-modules.md` (`2.2.0` и правило `guard_domain_training_cohort` для `validation`) и убрать упоминание нереализованного кадра `5` в `docs/integration/host-api.md`.
- [ ] Проверить `python3 -B -m tests.check_repo`, `python3 -B -m unittest tests.unit.test_package_boundary` и живой прогон `UnixSocketTransport` ↔ `/unidock serve`.
