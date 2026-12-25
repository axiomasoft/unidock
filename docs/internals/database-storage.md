# Хранение в PostgreSQL 19

База данных `fasynthes` работает в схеме `fs` на **PostgreSQL 19 UTF8** (проверка версии и кодировки выполняется в самой миграции `001_library.sql`). Все таблицы находятся в одном домене доверия; наружные TCP-порты не публикуются — связь идёт через закрытый Unix-сокет.

## Базовые домены

- `ident`: `text COLLATE "C" CHECK (octet_length(VALUE) BETWEEN 1 AND 160)` — строгие ASCII-идентификаторы для ключей, пространств, частей, якорей и причин пропусков.
- `digest`: `bytea CHECK (octet_length(VALUE) = 32)` — бинарный SHA-256.

## ER-диаграмма ядра

```mermaid
erDiagram
    document ||--o{ revision : "version_no"
    blob ||--o{ replica : "physical copies"
    blob ||--o{ revision : "sha"
    revision ||--o{ revision : "parent / depth"
    revision ||--o{ acquisition : "source + delivery_key"
    document ||--o{ tag : "namespace + label"
    handler ||--o{ snapshot : "reader spec"
    revision ||--o{ snapshot : "immutable builds"
    revision ||--o| head : "active snapshot"
    snapshot ||--o{ part : "ordinal"
    part ||--o{ block : "n, codec, sha256"
    block ||--o{ anchor : "ref"
    anchor ||--o{ link : "src/dst alignment"
    generation ||--o{ search_entry : "index cut"
    anchor ||--o{ search_entry : "fragment"
```

## Слои данных и инварианты

### 1. Оригиналы и генеалогия (`document`, `revision`, `blob`, `replica`, `acquisition`, `tag`)

- **`blob`:** дедуплицируемое хранилище метаданных файла (`sha` PK, `bytes >= 0`, `blocked`). Физические копии учитываются отдельно в **`replica`** (`managed`/`pin`, `held`/`lost`/`retiring`/`removed`, `retain_to`, `verified_at`).
- **`revision`:** строгая древовидная иерархия вхождений (прямой документ и вложения архивов). Инвариант ацикличности гарантируется на уровне СУБД **без триггеров**:
  ```sql
  depth smallint NOT NULL CHECK (depth BETWEEN 0 AND 32),
  parent_depth smallint GENERATED ALWAYS AS ((depth - 1)::smallint) STORED,
  FOREIGN KEY (parent, parent_depth) REFERENCES revision(rev, depth),
  CHECK ((parent IS NULL) = (depth = 0) AND (entry_no IS NULL) = (depth = 0))
  ```
  Любой цикл или «перепрыгивание» глубины физически невозможны даже при массовом `INSERT`.
- **`acquisition(source, delivery_key)`:** отделяет факт получения от содержимого и от `revision`. Несколько процессов хоста или агента могут работать в одной БД без смешения прав, группируя документы через **`tag(namespace, label, visibility)`**.
- **Граница мультитенантности (`D04`):** для взаимно недоверенных тенантов используются отдельные БД/установки либо per-tenant разделение `blob` (защита от side-channel дедупликации).

### 2. Слепки и адресуемые блоки (`handler`, `snapshot`, `head`, `part`, `block`)

- **`handler`:** реестр зарегистрированных обработчиков (`reader`, `profile`, `verifier`, `source`, `executor`) с состоянием `staged | enabled | draining | disabled` и закреплённым `spec` (SHA-256 манифеста).
- **`snapshot`:** неизменяемый результат разбора конкретной пары `(rev, reader)`. Состояние `sealed` требует ненулевых `manifest` и `inventory_proof`, а при `inventory = 'partial'` обязательно указывает `reason`.
- **`head`:** указатель на активный `snapshot` для новых запросов. Старые адреса всегда содержат собственный `snap` и продолжают читаться после обновления читателя.
- **`part`:** логическая часть документа (лист книги, страница PDF, слой `ocr1`, вложение, `member`). Строгие инварианты:
  - `state = 'stored'` ⇔ `blocks > 0`;
  - `state = 'empty'` ⇔ `blocks = 0` и `reason IS NOT NULL`;
  - `state = 'gap'` ⇒ `reason IS NOT NULL`.
- **`block`:** неделимая единица хранения и хэш-проверки:
  - `codec IN ('json1', 'zstd1', 'png1')`;
  - `raw_size BETWEEN 1 AND 1048576` (до 1 МиБ), `octet_length(body) BETWEEN 1 AND 1100000`;
  - `ALTER TABLE block ALTER COLUMN body SET STORAGE EXTERNAL;` — отключает двойное сжатие TOAST для уже сжатых `zstd1`/`png1`;
  - `CHECK (sha256(body) = packed_sha)`;
  - для несжатых кодеков `CHECK (codec = 'zstd1' OR (raw_sha = packed_sha AND raw_size = octet_length(body)))`;
  - **сжатое хранение `zstd1` (`D03`, `EXP-5`)**: кодирование/декодирование реализовано в `crates/pg/src/storage/blocks.rs` (`BlockCodec::{Json1, Zstd1}`, `decode_block`, `put_with_codec`) с выбором через `FS_RUNTIME.block_codec` и полной обратной совместимостью чтения всех прежних адресов `json1`. Ограничение распаковки защищает от zip/zstd-бомб.

### 3. Якоря, выравнивание и поиск (`anchor`, `link`, `generation`, `search_entry`, `observation_number`, `part_search_chunk`)

- **`anchor(snap, ref)`:** редкие точки входа в конкретный `block(snap, part, n)` с JSON-локатором. Селектор внутри блока проверяется декодером при чтении.
- **`link(src, a, dst, b, relation, method, certainty)`:** граф связей между якорями (в том числе выравнивание версий OCR `alignment_link` / `alignment_split` / `alignment_merge` из `adapters/ocr/layout/alignment.py`) с проверкой `CHECK (certainty BETWEEN 0 AND 1)`.
- **`generation` и `search_entry`:** версионируемый производный поисковый индекс (`building | published | retired`) с привязкой каждого фрагмента обратно к `anchor(snap, ref)`. В консолидированной миграции `011_stage20_schema.sql` (раздел 1) добавлены:
  - русская морфология **`fs.ru_unaccent`** (`unaccent` + `ё→е` + `pg_catalog.russian_stem`);
  - триграммный поиск **`pg_trgm`** поверх локаленезависимого ключа `fs.trgm_key` (работает для кириллицы даже в БД с `LC_CTYPE=C`);
  - нормализованный числовой индекс **`fs.observation_number (NUMERIC)`** для русских десятичных запятых, пробелов/NBSP и размерностей (`600,00`, `1 200,50`, `600×400`);
  - перекрывающиеся окна **`fs.part_search_chunk`** на стыках блоков внутри части (сбрасываются при встрече с запрещённым якорем);
  - ранжирование **`ts_rank_cd`** + `word_similarity` + буст точного числового совпадения и группировка по `acquisition.source` / `tag(namespace, label)`;
  - **`fs.tenant_blob(tenant, sha)`** для раздельной изоляции блобов взаимно недоверенных тенантов против Harnik side-channel.

### 4. Расширения `D12`, массовый staging, сиды и forward-compatible JSON (`011`)

- **`011_stage20_schema.sql` (раздел 2, D12)**: реестр расширений `fs.extension_registration` (`narrowing_only = true`), append-only журнал `fs.policy_history` и функция `fs.rollback_policy(...)`, которая при откате политики **строго повышает `gate.epoch`** и отзывает активные `release_vote`.
- **`011_stage20_schema.sql` (раздел 3, массовый поток)**: `UNLOGGED` таблица `fs.ocr_staging` (очистка через `TRUNCATE`), секционированная по `gen` таблица `fs.search_entry_stage` с `SECURITY DEFINER`-функциями `attach_search_stage`/`drop_search_stage` и zero-downtime проверка `NOT VALID` → `VALIDATE CONSTRAINT` на `observation_number`.
- **Раздельные сиды**: предметно-нейтральный `migrations/seeds/001_policy_baseline.sql` и опциональные сиды внутри модулей (`extensions/*/seed.sql`) применяются идемпотентно через `ops.seed`.
- **Forward-compatible JSON**: `crates/model/src/extensible.rs` (`ExtensibleObservation`, `ExtensibleMetadata` с `#[serde(flatten)]`) сохраняет неизвестные будущие поля при сериализации, не ослабляя строгие схемы D18 v1.

### 5. Права, аудит и пересмотр (`gate`, `audit`, `amendment`, `eligible_amendment`)

- **`gate`:** синглтон-строка (`CHECK (singleton)`) с текущим `space` (UUID), монотонно растущей `epoch`, флагом готовности `ready`, `watermark` и `active_index`.
- **`audit`:** журнал решений (`actor`, `action`, `object_id`, `decision`, `epoch`, `proof`).
- **Цепочка допуска к обучению (`009_review.sql`):**
  - `amendment` (исправление) и `review_action` (append-only; `reporter ≠ reviewer` с уникальным индексом `one_decision`);
  - `provenance` закрепляет `family` и `cohort IN ('synthetic', 'development', 'regression', 'evaluation', 'unknown')`;
  - `training_permission` и `training_revocation` разделяют проверку исправления и право использовать пример для обучения;
  - view `eligible_amendment` автоматически исключает любой пример при отзыве, просрочке, неверной когорте или **наличии любого другого файла той же `family` вне `synthetic`/`development`**.

## Структура адреса `address/1`

Каждое наблюдение адресуется неизменяемым JSON-объектом (`schemas/v1/address.json`):

```json
{
  "v": 1,
  "space": "01a2ac00-5c88-7055-8251-3cc7e8841053",
  "rev": "rev-id",
  "snap": "snap-id",
  "part": "ocr3",
  "ref": "ocr3-row42",
  "selector": { "kind": "record", "path": ["42"] }
}
```

Для ячеек таблиц `selector` имеет вид `{"cell": "B7"}`.

## Цепочка криптографических доказательств

```text
block_hash(n) = SHA-256([n, codec, SHA-256([snap, part, loc]), raw_size, raw_sha, packed_sha, bounds, SHA-256(addresses)])
part.proof    = SHA-256([loc, [block_hash_0, ..., block_hash_{k-1}], gap_reason])
End.proof     = SHA-256([part_proof_0, ..., part_proof_{m-1}])
```

Любое искажение тела блока, смещение порядка, потеря части или подмена причины пропуска ломает проверку `snapshot.inventory_proof` до публикации `head`.

## Ссылки

- Исходные миграции: `migrations/pg19/001..011` и [Схемы и миграции](../reference/schemas.md).
- Запланированный переход таблиц на доменные префиксы (`lib_`, `wrk_`, `pol_`, `hst_`, `srch_`, `rev_`): [backlog/pg-domain-prefixes](../../backlog/pg-domain-prefixes/README.md).
- Формулы координат, уверенности, Conformal Risk Control и `set_IoU`: [Математика и инварианты](mathematics.md).
