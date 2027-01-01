# Подключение хост-приложения к контейнеру `unidock`

[Документация](../README.md) · [Архитектура](../architecture/overview.md) · [Установка](../getting-started/installation.md) · [API хоста](host-api.md) · [Схемы и миграции](../reference/schemas.md)

`unidock` — **автономный, независимый от хостов Docker-пакет**. Репозиторий не содержит кода интеграции с конкретными приложениями (такими как Agelto или порталы закупок). Вместо этого внешнее хост-приложение подключает контейнер `unidock` у себя, настраивает его через конфигурацию, передаёт файлы по протоколу D18 и читает нормализованные наблюдения для собственного предметного анализа.

## Разделение ответственности

| Зона | Единственный ответственный | Правило |
|---|---|---|
| Получение файлов, загрузка из внешних источников, раскрытие внешних архивов, происхождение и отзыв | Хост-приложение | Сохраняет оригинал, цепочку вхождения и актуальные права доступа |
| Проверенная копия, опись частей, внутренние вложения, текст, таблицы, изображения, OCR, координаты, компактное хранение в PG 19 и пробелы | `unidock` | Неизменяемый слепок, устойчивые адреса и явные причины пропусков |
| Универсальная обработка областей и вызовы моделей (при явном включении) | `unidock` по политике хоста | Один владелец попытки; внешний ответ является предложением |
| Предметный анализ (сметы, цены, лоты, ТЗ, договоры), дедупликация, подтверждение и публикация | Хост-приложение | Предметные правила и эталоны не встраиваются в `unidock` |
| Разрешение на исправления и обучение | Хост выдаёт допуск; владелец модели ведёт набор и веса | Рабочее чтение не запускает обучение |

## Как подключить контейнер

1. Запустите отдельный проект Docker Compose с собственными томами (`deploy/compose.yaml`, привязка хост-клиента — `deploy/host.yaml`, шаблон переменных — [deploy/host.env.example](../../deploy/host.env.example)). Для встраивания внутрь родительского Compose-проекта хоста используйте overlay [deploy/embed.yaml](../../deploy/embed.yaml) (`FS_POLICY_MODE`, `FS_ALLOWED_ACLS`, read-only монтирование `tools.json`, sidecar `sender` под `profiles: [sender]` и Python sidecar `bridge` под `profiles: [bridge]`). Для подключения через `include:` без конфликта имени сервиса `app` используйте автономный prefixed-профиль [deploy/embed-standalone.yaml](../../deploy/embed-standalone.yaml) (сервисы `unidock-db`, `unidock-policy`, `unidock-init`, `unidock-app`, `unidock-sender`, `unidock-bridge`). Для не-Python хостов (PHP/Go/JVM/Node) поставляется read-only образ [deploy/Dockerfile.bridge](../../deploy/Dockerfile.bridge) (без секретов, `:ro` монтирование `/ipc`, entrypoint `adapters.host.sdk.bridge`).
2. Выберите готовый профиль каскада в `deploy/profiles/`:
   - `cpu-only.{env,yaml}` — полностью локальный разбор без внешних агентов и GPU (`block_codec: zstd1`);
   - `cpu-ocr-local.{env,yaml}` — автономный CPU-only контур + sidecar `ocr-cpu` (`deploy/Dockerfile.ocr-cpu`, `network_mode: none`, [профиль](../../deploy/profiles/cpu-ocr-local.yaml) монтирует каталог хоста `FS_MODEL_REGISTRY_HOST_PATH` (по умолчанию `./empty`) только для чтения в `/models`, для загрузки моделей укажите путь к реестру и [проверенный хеш `FS_OCR_MODEL_SHA`](local-ocr.md));
   - `cpu-hybrid-agent.{env,yaml}` — CPU-контур + точечная эскалация спорного хвоста в AGY/Codex (по умолчанию `FS_AGENT_GRANT=false`);
   - `gpu-hybrid.{env,yaml}` — опциональный офлайн vLLM-стек **`PaddleOCR-VL-1.6/1.8` + `Qwen3-VL-4B/8B-Instruct`** (`FS_GPU_ENGINE=vlm_gpu`, `unidock/vlm-gpu:current`) с безопасным откатом при `gpu_unavailable` (устаревший `DeepSeek-OCR-2` выключен).
3. Настройте поведение пакета переменными конфигурации без пересборки образов:
   - `FS_RUNTIME` — квоты пулов, `block_codec` (`zstd1` или `json1`), число попыток читателя, интервалы опроса, таймауты PostgreSQL и вложенная секция `synthesis` (`cascade_scheme`, `pdf_ocr_enabled`, `deepseek_ocr_enabled: false`, `disabled_engines: ["deepseek_ocr_2"]`, `ocr_dpi`, `ocr_max_pages`, `max_input_bytes`) — подробно в [installation.md](../getting-started/installation.md).
   - `FS_TOOLS_CONFIG` и `FS_DISABLED_TOOLS` — единый JSON-файл включения/выключения каждого инструмента и параметров синтеза (`deploy/tools.example.json`); попытка включить инструмент из `disabled_tools` завершается отказом fail-closed (`tool_hard_disabled`).
   - `FS_LOCAL` / `FS_HOST` — раздельные UID/GID и имена источников для проверки peer-учётных данных Unix-сокета (оба UID обязаны быть `>= 1000` и различаться; `www-data` `33:33` не допускается).
   - `FS_POLICY_MODE` (`strict_allowlist` | `host_direct_and_allowlist` | `host_validated_origins`), `FS_ALLOWED_ACLS` (по умолчанию `["acl"]`; алфавит строго `^[A-Za-z0-9_-]{1,160}$`, двоеточие `:` запрещено; поддерживаются точные строки и префиксы `namespace_*`, голый `*` запрещён) и `FS_ALLOWED_PATHS` (допустимые пути вхождений).
   - `FS_IMAGE_PREFIX`, `FS_APP_MEM_LIMIT`, `FS_APP_CPUS`, `FS_APP_PIDS_LIMIT`, `FS_DB_MEM_LIMIT`, `FS_SCRATCH_SIZE`, `FS_RESTART_POLICY` — настройка образов и лимитов контейнеров при встраивании.
4. Подключайте хост-клиент **только к тому IPC** (Unix-сокет `/ipc/library.sock`). Не давайте хост-приложению доступ к Docker-сокету, SQL PostgreSQL 19, томам оригиналов или ключам политики.

## Переопределяемый клиентский SDK (`adapters/host/sdk/`)

Для быстрого встраивания любого внешнего приложения или агента пакет поставляет базовые переопределяемые классы:

- **`HostClient`** — приём (`ingest`, `safe_ingest` с автоматической сверкой квитанции через `host.status` при обрыве без слепого повтора), проверка статуса и восстановление квитанции (`status`, `recover_receipt`), постраничное и точечное чтение (`read_page`, `read_address`, `read_all` с ретраем исключительно `TransportLostError` с прежним курсором) и регистрация исправлений (`register_feedback`) с типизированными ошибками (`PolicyDeniedError`, `SchemaError`, `ReceiptConflictError`, `SourceDeniedError`, `AuthorityUnavailableError`, `TransportLostError`).
- **CLI/stdio-мост (`adapters/host/sdk/bridge.py`)** — готовые подкоманды `health`, `ingest`, `ingest-file` (`--stdin`, `--auto-recover`), `status`, `recover`, `read-page`, `read-address`, `read-all` (`--ndjson`, `--cursor-file` с атомарным сохранением курсора через `FS_BRIDGE_SCRATCH_DIR`) и `read-domain` (прямая конверсия в `DomainDocument`).
- **CLI предметных модулей (`extensions/cli.py`)** — автономная проверка контрактов (`verify`) и анализ `DomainDocument` / снимков `host.read` (`analyze --module estimates|tz|procurement_reconcile --format unidock|attached_v2|compact_v3 --verify`).
- **Предпусковая проверка (`ops/preflight.py`)** — валидация `FS_LOCAL`/`FS_HOST`, `FS_POLICY_MODE`/`FS_ALLOWED_ACLS`, CPU-only ограничений `FS_RUNTIME`, контрольных сумм `SHA256SUMS` / `method.lock`, локальных моделей (`ModelBundleLoader` с `resolve_rollout_active=True`) и опциональной проверки живого Unix-сокета (`--socket`).
- **`IngestManifestBuilder`** — сборка и строгая валидация манифестов D18 (`build_direct`, `build_archive_entry`) с переопределяемыми `make_delivery_key` и `make_acl`.
- **`PolicyHook`** — сужающий fail-closed хук допуска (`before_ingest`, `before_read`, `before_consume`, `before_feedback`); готовые реализации `AllowlistPolicyHook` и opt-in `AllowAllPolicyHook`.
- **`ResultConsumer`** — потоковая обработка страниц, явных пропусков и курсоров продолжения (`on_part`, `on_item`, `on_gap`, `on_complete`, `save_cursor`, `load_cursor`); эталонная реализация `CollectingResultConsumer` валидирует каждый `address/1` по `schemas/v1/address.json`.
- **Транспорты D18 (без SQL и Docker-томов):**
  - `DockerClientTransport` — запуск изолированного клиентского контейнера;
  - `UnixSocketTransport` — прямой обмен Wire v1 по `/ipc/library.sock` на чистом Python (включая потоковые ответы `host.read` до 25 МиБ);
  - `UnidockBinaryTransport` — вызов локального бинарника `/unidock` внутри sidecar с примонтированным `/ipc` (поддерживает явный `scratch_dir` и потоковый `stream=True` режим через `memfd_create` без записи в `<unidock_root>/tmp`).
- **Мост в предметные модули (`adapters.extensions.snapshot_to_domain_document`)** — нейтральное преобразование `parts`/`items` из `host.read` в `DomainDocument` с сохранением `address/1`, метаданных листов (`sheet_name`, `visibility`) и явных `gap`-частей.

## Стабильная граница D18 v1

Единственный межпроектный контракт — D18 через Unix-сокет: [host-ingest.json](../../schemas/host/v1/host-ingest.json), [host-response.json](../../schemas/host/v1/host-response.json), [host-read.json](../../schemas/host/v1/host-read.json) и [address.json](../../schemas/v1/address.json). Их контрольные суммы закреплены в [tests/unit/test_package_boundary.py](../../tests/unit/test_package_boundary.py).

1. **Фиксация отправки**: в одной транзакции с версией хост сохраняет источник, `external.*`, `origin`, `acl`, `bytes`, `sha`, стабильный `delivery_key` и команду поставки. Хеш файла не заменяет права.
2. **Доставка**: байты передаются через `host.ingest`. При неопределённом исходе вызывается `host.status` с той же командой. Квитанция подтверждает хранение версии; готовность слепка проверяется отдельно.
3. **Чтение**: страницы `host.read` и `next` сохраняются атомарно. Потеря ответа повторяется с прежним запросом. Пробелы, конфликты и неизвестный остаток не превращаются в пустые значения.
4. **Проверка прав**: перед повторным использованием проверяется разрешение на всю цепочку. При `Denied` или отставании политики выдача закрывается без автоматического обхода через старый источник.
5. **Совместимость**: несовместимое изменение получает новый протокол, параллельный переход и тест возврата.

## Рекомендуемые режимы перехода на стороне хоста

| Режим | Источник данных для публикации | Условие перехода |
|---|---|---|
| `legacy` | Прежний обработчик хоста | Исходное состояние |
| `shadow` | Только `legacy` | Новый путь читает копию разрешённой версии без публикации, списания и обучения |
| `pilot` | Один заранее выбранный источник для каждой группы | После допуска по группе, проверки прав и отката |
| `primary` | `unidock` для принятых групп | После E09, G13, независимой оценки качества D15 и решения владельца |
| `retired` | `unidock` | Отдельное изменение в репозитории хоста по каждому снятому компоненту |

При откате останавливается постановка новых заданий выбранной группы, сверяются неизвестные исходы и дельта, восстанавливается соответствие версий и запретов; журнал отзывов не откатывается.

## Короткий сценарий подключения независимого хоста (5 шагов)

1. **Сборка из чистого дерева:** выполните `./ops/build.sh` и проверьте идентификаторы образов `unidock/application:current` и `unidock/database:current`.
2. **Запуск автономного стека:** задайте разрешённые пути `FS_ALLOWED_PATHS` (например, из [demo-paths.json](../../deploy/demo-paths.json)) и поднимите сервисы с профилем `cpu-only` (`docker compose -f deploy/compose.yaml -f deploy/profiles/cpu-only.yaml up -d --wait`).
3. **Передача файла (D18):** соберите манифест через `IngestManifestBuilder` и отправьте байты через `HostClient.ingest` / `deploy/host.yaml`. При потере ответа сначала сверьте статус через `host.status` с тем же `delivery_key` и `request_sha`.
4. **Чтение и проверка слепка:** получите постраничные наблюдения через `HostClient.read_all` / `host.read`, проверяйте `address/1` по [address.json](../../schemas/v1/address.json) и сохраняйте явные пропуски (`gaps`) без подмены пустыми значениями.
5. **Резервная копия и сверка:** выполните холодную копию и проверку на отдельном проекте (`python3 -B -m ops.volumes save`, `restore`, `/unidock verify-store`), затем сверьте чтение прежних адресов.

## Поддержанные возможности и действующие пределы (ранняя пред-альфа)

| Категория | Текущее состояние | Действующие пределы / условия допуска |
|---|---|---|
| Форматы в базовом `reader-worker` | **11 цифровых форматов:** `XLSX`, `XLSM`, `XLSB`, `ODS` (нативный потоковый), `DOCX`, `XLS`, `DOC` (`PlcPcd`), `RTF`, `XML`, `TXT` (UTF-8/UTF-16/CP1251/IBM866/KOI8-R), нейтральный ZIP+XML/TXT (`gsfx`) | Учебный профиль `D17`: вход ≤ 12 МиБ, оригинал ≤ 16 МиБ, раскрытие ≤ 16 МиБ, ≤ 256 элементов, 256 МиБ адресного пространства, 30 с активного обмена, [до 55 с с ожиданием](../reference/reader-deadlines.md) (сметный разбор `GGE`/`GSFX`/`КС-2`/`АРПС` — в `extensions/estimates/`) |
| Хранение и поиск в PG 19 | Неизменяемые слепки (`json1` до 2000 B и `zstd1`, растры в `lib_blob` + `lib_ir_raster_ref`), поиск `simple`, `ru_unaccent`, `pg_trgm`, `PG_UNICODE_FAST`, `dict_int`, `fs.ru_tech`, `confusable_key`, `code_tokens`, `observation_number`, `part_search_chunk` | Квоты пулов `local`/`host` по 16 МиБ при создании (меняются через `FS_RUNTIME` и `init register`); без TCP-портов БД; [опись миграций](../../migrations/pg19/SHA256SUMS) |
| Предметные модули `D12 v2` | 4 барьера `narrowing_only` (`biscuit-auth`, `FORCE RLS` + `pol_derived_lineage` в `014`, изолированный runner, Proof & Coverage Gate); внешние пакеты `extensions/{estimates,tz,procurement_reconcile}/` | Модули только сужают допуск; предметные правила и эталоны не встраиваются в ядро |
| PDF и OCR (`D16`) | Pure-Rust Gatekeeper (`hayro-syntax 0.7.2`, 12 гейтов `G0–G11`) + `pdf-render-worker` + `PP-OCRv6`/`MultiTaskCellCriticV2` | **Штатный PDF/OCR по умолчанию закрыт** до независимой выборки `D15` и приёмки `E05` |
| Внешние агенты и API (`D00`, `D11`) | Прямые адаптеры (`cli_live`, OpenAI Responses `store=false`, Anthropic, compatible/vLLM) | **По умолчанию выключены** до явного опт-ина и приёмок `D07`, `E08`, `E13` |
| Физическое удаление (`D13`) | Режим удержания `keep`, освобождение только в `preview` | **Физическое удаление отключено** до проверки гонок и восстановления в `E14` |

## До первого удаления старого кода на стороне хоста

Снятие любого дублирующего компонента в хост-приложении рекомендуется выполнять только после:

- восстановления исходного поведения и сравнения старого и нового пути на общей разрешённой описи;
- отсутствия необъяснённых потерь и ложных подтверждений, проверки значений и адресов по каждой группе;
- проверки отсутствия обращений прежних потребителей (включая очереди, расписания и динамические регистрации);
- проверенного отката и независимой резервной копии исходников хоста;
- явного решения владельца.

## Продвижение очереди

В контейнере `app` выполните `/unidock progress`. Для оповещений проверяйте поле `ok` в JSON `progress/1`. При `false` разберите все причины из `stalled_reasons`. Застой очереди сам по себе не меняет `ready` и не блокирует чтение готовых снимков.

| Причина | Действия оператора |
|---|---|
| `stale_building` | Сборка длится больше 300 с. Проверьте работу `reader-worker` и число просроченных аренд `expired_leases` в `/unidock metrics`. Состояние снимка вручную не меняйте. |
| `consecutive_failures` | После трёх ошибок подряд проверьте `reason` и `sqlstate` в журнале очереди, доступность БД и число отложенных ревизий `deferred_revisions`. Счётчик сбрасывает успешная обработка, пустой опрос его сохраняет. |
| `pending_age_exceeded` | Старейшая ревизия ждёт больше 300 с. Сравните `pending_count` и `last_sealed_at` в двух отчётах. При `queue shed` проверьте свободное место и лимит памяти, временно уменьшите поток новых документов. |
| `lost_replicas` | Проверьте подключение тома `/originals` и выполните `/unidock verify-store`. При подтверждённой потере сохраните тома и следуйте регламенту восстановления ниже. |

После устранения причин повторите `/unidock progress`. При пустой очереди `oldest_pending_age_s` равен `null`, до первого запечатывания `last_sealed_at` и `seconds_since_last_seal` также равны `null`.

## Регламент расследования несовпадений журнала и `checksum_failures` (D13 / E14)

Дефолт **`keep` (`D13`) остаётся включённым** (`FS_TOOL_PHYSICAL_DELETION_ENABLED=false`). Операционное подписание `D13`/`E14` выполнено **2026-12-27 (`vostrikov`)** после прохождения Rust E14, Docker DR, `quint` 7/7 (`specs/core_safety.qnt`) и `sudo ./ops/verify_dm_flakey.sh` — opt-in включение физического удаления (`release_vote` / `crypto-shredding`) допускается по регламенту ниже.

### 1. Порядок взаимодействия с внешним хостом при `E14` и `crypto-shredding`

- **Удержания и споры (`pol_original_hold` / `pol_finding`):** размещение удержания (`keep_source`) или открытие замечания (`report_issue`) автоматически отзывает активные голоса освобождения (`pol_release_vote.withdrawn` через триггеры `expire_hold` / `expire_issue`).
- **Несколько владельцев:** снять удержание вправе только тот же `owner_id` (`release_hold`). Частичное освобождение не разрешает `arm_retirement` — требуются снятие **всех** удержаний, истечение `retain_to` и валидный голос `pol_release_vote`.
- **Удаление и `crypto-shredding`:** физический `unlink` и затирание/fsync/unlink per-object DEK (`DekKeyStore::shred_dek`, запись надгробия `.shredded`) выполняются только после `COMMIT` транзакции `arm_retirement` и до `finish_retirement`. Восстановленные из холодного бэкапа конверты `ShredEnvelope` для shredded-объектов необратимо возвращают `Error::Denied`, а удерживаемые объекты расшифровываются и читаются без потерь.

### 2. Несовпадение журнала отзывов или барьера (`Error::Journal`)

1. **Остановить выдачу (fail-closed):** система автоматически блокирует `read`/`search`/`status` при расхождении эпохи или водяного знака между `/authority` и `/journal`. Не обходить проверку и не очищать `/journal/denials`.
2. **Диагностика:** выполнить `/unidock ready`, проверить `sha256sum` и содержимое `/authority/denials` и `/journal/denials` (а также `identity` и `space`).
3. **Если `/authority/denials` — строгое расширение `/journal/denials`:** выполнить `/unidock reconcile` и подтвердить совпадение эпохи и прохождение `/unidock ready`.
4. **Если префикс разошёлся или файл повреждён:** оставить сервис остановленным, сохранить копию томов для разбора, восстановить установку на **новом** Compose-проекте через `python3 -B -m ops.volumes restore <new_project> <backup_dir>` (проверка независимого свидетеля `authority`/`journal` встроена) и повторно пройти `ops/dr_check.py`.

### 3. `checksum_failures > 0`, сбой `pg_amcheck` или `verify-store`

1. **Остановить запись:** `docker compose -p <project> -f deploy/compose.yaml stop app`, зафиксировать текущее состояние томов и логи без перезаписи оригиналов.
2. **Запустить полную DR-диагностику:** `python3 -B -m ops.dr_check --project <project> --report target/reports/dr.json` — фиксирует `SHOW data_checksums`, `sum(checksum_failures)` из `pg_stat_database`, `pg_amcheck --heapallindexed`, `/unidock verify-store`, `/unidock ready` и метрики `observability/1` (`unlinked_open_fds`, `originals_du_bytes`, `df_minus_du_bytes`, `n_dead_tup`).
3. **Локализовать область:**
   - при `verify-store` ошибке проверить строки `lib_replica` с `state = 'held'` / `'lost'` и сверить контрольные суммы файлов в `/originals` (чтение без модификации);
   - при `checksum_failures > 0` или ошибке `pg_amcheck` выявить затронутые таблицы/индексы и **не** выполнять `REINDEX`/`VACUUM FULL` поверх единственной копии.
4. **Восстановить и подтвердить:** развернуть проверенную холодную резервную копию на чистом проекте (`python3 -B -m ops.volumes restore`), выполнить повторный `ops/dr_check.py` (критерий допуска: `data_checksums = "on"`, `checksum_failures == 0`, `amcheck_ok = true`, `verify_store_ok = true`, `metrics.schema == "observability/1"`), сверить чтение контрольных адресов `address/1` и только после этого фиксировать инцидент и решение владельца.
