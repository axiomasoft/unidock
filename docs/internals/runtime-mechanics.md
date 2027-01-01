# Процессы и механики исполнения

[Обзор архитектуры](../architecture/overview.md) · [Хранение сложных структур](document-representation.md) · [Переходы G0–G17](state-machine.md) · [Контуры обучения](learning-pipeline.md)

Документ описывает живые рабочие циклы `unidock` от приёма файла от хоста до чтения, доставки событий, удержания, резервного копирования и пост-коррекции.

## 1. Сквозная схема процессов

```mermaid
sequenceDiagram
    participant H as Хост (D18)
    participant C as Координатор unidock
    participant W as reader-worker (seccomp)
    participant DB as PostgreSQL 19 (fs)
    participant S as Получатель (sink)

    H->>C: host.ingest (Wire v1: 1, 2*, 3)
    C->>W: probe (без доступа к PG)
    C->>DB: receive_bound (advisory locks 011: ns=1->2->3->99)
    DB-->>C: receipt (accepted, doc, rev)
    C-->>H: host.response (квитанция приёма)

    C->>DB: start + plan + claim (SKIP LOCKED, fence)
    C->>W: read (stream/1, CgroupGuard)
    W-->>C: Inventory, Part, Block*, Gap?, End
    C->>DB: put_with_codec + anchor + block.stored
    C->>DB: finish_part -> seal -> promote (head.promoted)
    DB-->>S: wrk_delivery (event v1)
    S->>S: sink.inbox + sink.effect
    S-->>DB: acknowledge (ACK v1)
```

## 2. Приём и идемпотентность (`host.ingest` / `host.status`)

- Обмен идёт по Unix-сокету `/ipc/library.sock` кадрами Wire v1 (`1` JSON, `2` чанк ≤ 65 536 Б, `3` EOF с длиной и SHA-256, `4` ответ; кадр отмены не реализован).
- Входящие байты сначала пишутся во временный файл на томе оригиналов со сверкой длины, SHA-256 и обратного чтения (`G0`).
- Изолированный `probe` классифицирует формат; архивы верхнего уровня отклоняются с `requires_expansion` (внешние архивы раскрывает хост).
- `receive_bound` (`004_hst.sql`, `SECURITY DEFINER`) под 3-уровневой иерархией `pg_advisory_xact_lock*` (`011_gate_advisory_pitr_rls.sql`, без синглтона `lib_gate FOR UPDATE`) и `ns=99` outbox lock сохраняет `lib_blob` (или `lib_tenant_blob`), `lib_replica`, `lib_document`, `lib_revision`, `lib_acquisition` и событие `revision.added`.
- Повтор по `(source, delivery_key)` сверяет `request_sha`; при потере ответа хост сначала вызывает `host.status` и повторяет отправку байтов только при `{state: "absent"}`.

## 3. Очередь, изоляция воркеров и запечатывание слепка

- [Представление `fs.pending_read`](../../migrations/pg19/024_pending_read.sql) объединяет первичное чтение и явные пересборки. В `fs.wrk_first_read` хранится одна отметка на ревизию. При первом чтении используется время самой ранней видимой квитанции, при пересборке — время создания нового снимка. Обе ветви проверяют видимость источника и `path_ok`.
- При обновлении до 024 установщик однократно заполняет очередь из прежнего представления. Запускайте его без ограничения `unidock.tenant` с изоляцией `READ COMMITTED`. Приём квитанции и завершение сборки синхронизируются блокировкой ревизии. Для этих операций и установки миграции фиксированный снимок транзакции запрещён.
- `start` (`crates/pg/src/storage/blocks.rs`) создаёт `lib_snapshot` (`state = 'building'`, уникальный `build_key`).
- `plan` регистрирует `lib_part` (по описи `Inventory`) и задания `wrk_job` (`stage = 'read'`; при необходимости PDF/OCR `add_ocr` добавляет `stage = 'ocr'` с зависимостью от `read`).
- `claim` берёт задание через `FOR UPDATE ... SKIP LOCKED`, увеличивает `fence`, выставляет `expires` и проверяет `path_ok(s.rev)`.
- `reader-worker` и `pdf-render-worker` запускаются под фильтром `seccomp` (`SECCOMP_RET_KILL_PROCESS`), Landlock и запечатанным `memfd_create` (без `sqlx`, `tokio`, `reqwest`, сети и ФС) и под `CgroupGuard` (`crates/process/src/cgroup.rs`, `cgroup v2` с `cgroup.kill` и строгим режимом `FS_CGROUP_STRICT`).
- Каждый блок записывается через `put_with_codec` (`json1` до `2000 B` или `zstd1`, а новые растры — в `lib_blob` + `lib_ir_raster_ref` согласно миграции `012`): атомарно вставляются `lib_block`, `lib_anchor` и событие `block.stored`, затем выполняется контрольное обратное чтение и декодирование.
- `finish_part` фиксирует `stage_result`, `stage_proof` и `state` (`stored` / `empty` / `gap`).
- `seal` проверяет совпадение дерева хэшей всех частей с `End.proof` и переводит слепок в `sealed`. При `inventory = 'complete'` и отсутствии текущего указателя `promote` обновляет `lib_head` и пишет `head.promoted`.

## 4. Аренды, сброс нагрузки и наблюдаемость (`E12`)

- **Heartbeat и `reap_expired()`:** периодически освобождает только просроченные аренды заданий, которые **ещё не дошли** до внешней отправки (`not_sent`, `D07`; правило `max_retries=0` относится к внешним отправкам, локальные повторы сборки ограничены `reader_attempts`). Воркер со старым `fence` получает отказ.
- **Приоритетный `LoadShedder`:** интегрирован в координатор (`tick()`, `host::serve_with_admission()` и `process_one()`); сохраняет критичные проверки/reap `P0` и `host.status`/`host.read` (`P1`) при сбросе `P2`-нагрузки без нарушения `D07` (`not_sent`, `max_retries=0`).
- **Метрики (`observability/1`, `/unidock metrics`):** `expired_leases`, `unlinked_open_fds`, `originals_du_bytes`, `df_minus_du_bytes`, `n_dead_tup`, `max_backend_xmin_age`, `goodput/attempts`, `consumer lag`, `load_shedder` (`admitted`/`shed`/`total_admitted`/`total_shed`/`pressure`/`max_pressure`).

## 5. Построение поискового индекса и полный обход (`D05`)

- Индексатор читает только запечатанные блоки через `TextProjector` + `SegmentAssembler` (`crates/pg/src/search/projection.rs`), порциями по 128 блоков (не прерывая сборку сегментированной строки).
- Массовая заливка идёт в **секционированную по `gen` таблицу** `fs.srch_entry_stage` (`attach_search_stage(gen)` → `INSERT` → переключение поколения `switch_index` → `drop_search_stage(gen)`), без блокирования рабочего чтения.
- Промежуточные пачки OCR пишутся в `UNLOGGED`-таблицу `fs.wrk_ocr_staging` (очищается через `TRUNCATE`).
- Для ответа по всей библиотеке используется `start_scan` / `accept_item`: фиксируется неизменяемая опись, на каждом шаге перепроверяются права и возвращается явный отчёт об остатке.

## 6. Чтение хостом (`host.read`) и транзакционная доставка (`D08`)

### Чтение по квитанции
- Клиент передаёт `data` квитанции `host.ingest`/`host.status` и либо постраничный запрос (`limit 1..128`, без состояния курсора в БД), либо точный `address/1`.
- На каждой странице и при точном чтении координатор заново проверяет `lib_gate.epoch`, `watermark`, `path_ok(rev)`, `readable(snap, ref)` и отсутствие споров.
- Полученный курсор закреплён за конкретным `snap` (смена `lib_head` не подменяет данные на середине обхода).

### Доставка событий (`event v1`)
- Триггер `enqueue()` на `wrk_event` раскладывает записи в `wrk_delivery` для всех активных подписчиков `wrk_subscriber`, подписанных на соответствующий `kind`.
- Все подписчики используют `wire_version = 1` ([schemas/v1/event.json](../../schemas/v1/event.json)). Вычисляемая колонка `shadow` (`NOT ('quality.changed' = ANY(event_kinds))`) помечает теневых подписчиков, которые ещё не поддерживают события пост-коррекции `quality.changed` — запрос `crates/pg/sql/application.sql` пропускает таких подписчиков при боевом применении.
- Перед применением (`crates/pg/src/catalog/delivery.rs`) вычисляются `can_apply` и `head_generation` под `guard(epoch)`.
- Получатель в своей БД (`migrations/consumer/inbox.sql`) атомарно фиксирует `sink.inbox` и `sink.effect` (и, при ревизии исправлений, `migrations/consumer/revise.sql`), затем отправляет независимый `ACK` (`schemas/v1/ack.json`). Потеря `ACK` или очистка `inbox` восстанавливаются через `resync`.

## 7. Политики, удержание, `crypto-shredding`, DR и пост-коррекция

- **Отзыв (`G12`):** `revoke_path` закрывает источник и всех потомков в дереве `lib_revision`, повышает `lib_gate.epoch` и публикует `revision.revoked`.
- **Расширения `D12` и откат политики:** `pol_extension_registration` допускает только `narrowing_only = true`. Функция `fs.rollback_policy(...)` откатывает политику, повышает `epoch` и отзывает активные `pol_release_vote`.
- **Удержание и удаление (`D13`, `E14`):** по умолчанию `keep`; освобождение работает в `preview`. Поддерживается опциональный per-object DEK `crypto-shredding` (`ring::aead::AES_256_GCM`, конверт v2 с обратной совместимостью v1 и volatile zeroization ключей); техническая аттестация и операционное подписание `D13`/`E14` выполнены (`vostrikov`, `2026-12-27`), при этом fail-closed дефолт `keep` сохранён.
- **Резервное копирование и DR:** `ops/volumes.py save|restore` снимает/восстанавливает четыре постоянных тома; `ops/dr_check.py` проверяет `checksum_failures == 0`, `pg_amcheck`/`bt_index_check`, `verify-store`, `ready` и `metrics`.
- **Пост-коррекция (`G14–G17`):** `report_issue` → обход `influence` (при неполной карте консервативный запрет `whole_snapshot`) → перепроверка вне транзакции БД → `resolve_issue`/`fixed`/`dismissed` + публикация `quality.changed`.
