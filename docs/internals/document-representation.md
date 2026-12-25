# Хранение сложных структур файлов в PostgreSQL 19

[Хранение в PostgreSQL 19](database-storage.md) · [Процессы и механики](runtime-mechanics.md) · [Контуры обучения](learning-pipeline.md) · [Схемы и миграции](../reference/schemas.md)

На этой странице описано, как `unidock` переносит произвольные и вложенные форматы (таблицы с формулами и объединениями, многостраничные PDF со скрытыми слоями и OCR, DOCX с вложениями, XLSB, ODS, нейтральные ZIP+XML/TXT `gsfx`, TXT и архивы) в неизменяемые и адресуемые структуры PostgreSQL 19 **без потери контекста и без подмены `0` / `""` / `absent` / `gap`**.

## 1. Общая иерархия хранения

```mermaid
flowchart TD
    B["lib_blob / lib_tenant_blob + lib_replica\n(физические байты, SHA-256)"] --> R["lib_revision\n(дерево вхождений, depth 0..32)"]
    D["lib_document + lib_acquisition + lib_tag\n(идентичность, происхождение, ACL)"] --> R
    R --> S["lib_snapshot\n(неизменяемый слепок rev + reader)"]
    S --> H["lib_head\n(активный слепок для новых запросов)"]
    S --> P["lib_part\n(лист, страница PDF, вложение, документ)"]
    P --> BL["lib_block\n(json1 / zstd1 / png1, raw_size <= 1 МиБ)"]
    BL --> A["lib_anchor\n(редкие точки входа snap, ref)"]
    A --> L["lib_link\n(связи и выравнивание версий OCR)"]
    A --> SR["srch_entry / srch_part_chunk / srch_observation_number\n(производный поисковый индекс)"]
```

- **Физический уровень (`lib_blob`, `lib_replica`, `lib_tenant_blob`):** байты хранятся на отдельном томе с проверкой длины и обратного чтения; при недоверенных тенантах используется изоляция `(tenant, sha)`.
- **Дерево редакций и вложений (`lib_revision`):** внешние архивы, раскрытые хостом, хранятся как ациклическое дерево с `depth BETWEEN 0 AND 32` и составным `FOREIGN KEY (parent, parent_depth) REFERENCES lib_revision(rev, depth)`.
- **Разбиение на части (`lib_part`):** каждая логическая единица (лист книги, страница PDF, вложение Office, XML-поток) получает стабильный `part`, физический `ordinal`, `locator` (метаданные формата/календаря/пути), состояние (`stored` / `empty` / `gap`), `blocks` и `proof`.
- **Блоки (`lib_block`):** неделимая единица хранения и хэш-контроля (`raw_size <= 1 МиБ`, `packed_size <= 1 100 000` байт, `STORAGE EXTERNAL`). Кодек `zstd1` сжимает JSON-блоки с полной обратной совместимостью чтения `json1` (`crates/pg/src/storage/blocks.rs`).

## 2. Пакетирование и сегментация больших строк

Читатель (`crates/readers/src/dispatch.rs`) формирует поток `Block` для каждой части двумя способами:

1. **Группировка коротких строк (`grouped = true`):** строки упаковываются в пакет до **128 записей** или **65 000 байт**, чтобы не раздувать число строк и событий `block.stored`.
2. **Сегментация сверхбольшой строки (`> 1 МиБ`, до `24 МиБ`):** строка режется по границам символов UTF-8 на сегменты до **400 000 байт** с явными маркерами `segment`, `range`, `last` и общим SHA-256 полной строки (`record`).

Пример сгруппированного блока и сегментированной записи:

```json
{
  "v": 1,
  "kind": "rows",
  "cells": {},
  "strings": {},
  "records": [
    { "row": 1, "cells": { "A1": { "v": 1, "cell": "A1", "cache": { "state": "present", "lexeme": "125.00" } } } }
  ]
}
```

```json
{
  "row": 42,
  "record": "<sha256 полной JSON-строки>",
  "segment": 0,
  "range": [0, 399998],
  "last": false,
  "fragment": "{\"row\":42,\"cells\":{..."
}
```

При чтении (`crates/pg/src/storage/blocks.rs`, `crates/pg/src/search/projection.rs`) `SegmentAssembler` проверяет непрерывность `segment` (0, 1, …, max 64), совпадение `record`, стыковку байтовых диапазонов `range` и итоговый SHA-256 перед разбором JSON. Якоря сегментов именуются как `<base_ref>-s1`, `<base_ref>-s2`, …

## 3. Представление по форматам

| Формат | Движок (`crates/readers/src/`) | Что такое `lib_part` | Как хранятся сложные структуры и пропуски |
|---|---|---|---|
| **XLSX / XLSM** | `xlsx/mod.rs`, `xlsx/sheet.rs`, `opc/sst_arena.rs` | Один лист книги (`sheet1`, …) | 7-слойная модель ячейки (`schemas/v1/cell.json`): `type`, `style`, `formula`, `cache.state` (`absent` / `empty` / `empty_string` / `present` / `invalid` / `error`), `visibility` (`sheet`/`row`/`col`), `merge_origin` (без разворачивания прямоугольников), `master_cell`/`master_anchor` для shared-формул (без дублирования текста), `sst_index` (дисковая `SstArena` интегрирована в поток XLSX внутри песочницы `reader-worker` через предвыделенный unlinked `MmapMut` до `seccomp`-изоляции без дополнительных сисколлов и протестирована на > 16 МиБ), `raw_ref` |
| **XLS (BIFF)** | `office/binary/biff.rs` | Один лист книги | Прямой разбор записей `MULRK`, формул и календаря `date1904`; при неполной реконструкции формулы фиксируется `gap = "biff_formula_projection"` |
| **DOCX** | `office/mod.rs` | Документ + отдельные части на вложения | Вложенные таблицы, правки `w:ins`/`w:del`, дедупликация `mc:AlternateContent` (`Choice` vs `Fallback`), пометка скрытого текста `w:vanish` (`hidden: true`). Встроенные файлы `word/embeddings/*` разбираются рекурсивно (глубина ≤ 2, ≤ 4 МиБ); непрозрачные `.bin` получают явный `gap = "unsupported_layer"` |
| **DOC (OLE2)** | `office/binary.rs` | Текстовый поток | Безопасный разбор `PlcPcd` без LibreOffice; явные `gap` на потерю форматирования и `/ObjectPool/` |
| **RTF** | `office/rtf.rs` | Поток документа | Кодировки `ansicpg1251`/Unicode, явные `gap` на встроенные объекты |
| **PDF (структура)** | `office/pdf.rs`, `office/pdf_obj/` | Одна страница (`/pages/N`) | Pure-Rust Gatekeeper на `hayro-syntax 0.7.2` (12 гейтов `G0–G11`, OCMD `/VE`, GState/векторы, `/Sig` diff, JBIG2 prescan) + одноразовый `pdf-render-worker`. Базовый читатель помечает `gap = "pdf_structure_only"` |
| **PDF + OCR-слой** | `crates/pg/src/storage/pages.rs`, `adapters/ocr/` | Та же часть `/pages/N` (до `seal`) | Стадия `ocr` (с миграции `012`) пишет растры в `lib_blob` + `lib_ir_raster_ref` (новые `png1` в `lib_block` запрещены), разреженные уточнения — в `lib_ir_overlay`, наблюдения — по `schemas/ocr/v2/observation.json` с `transform-dag.json` (`transform/2`, `< 0.00051 pt`) и `tsr-grid/1` |
| **GSFX (нейтральный контейнер)** | `office/gsfx.rs` | `Data.xml` / `Properties.txt` + опись | Потоковый нейтральный разбор ZIP+XML/TXT (`windows-1251`/UTF-8, без доменного парсинга смет в ядре). Сметная семантика GSFX вынесена в `extensions/estimates/parsers/` |
| **ODS** | `office/ods.rs` | Один лист книги | Полноценный нативный потоковый читатель ODF 1.2–1.4 (`quick-xml`, без `f64`, ячейки/формулы/объединения/стили/`display_factor`) |
| **XLSB** | `office/xlsb.rs`, `office/xlsb_biff12.rs` | Один лист книги | Нативный потоковый читатель BIFF12 поверх `SstArena` + 2-уровневый аудитор формул `Decimal` (`crates/core/src/formula_audit/`) |
| **TXT** | `office/encoding.rs` | `/` (построчно) | Детерминированное определение `UTF-8`, `UTF-16LE`/`BE`, `windows-1251`, `IBM866`, `KOI8-R`; у каждой строки сохраняются `range` (байтовые смещения), `encoding` и `text` |
| **Архивы** | `archive/zip.rs`, `adapters/batch/archives.py` | Внешние: дерево `lib_revision`; внутренние: `lib_part` | Внешние архивы на входе `host.ingest` отклоняются с `requires_expansion` (раскрывает хост); многотомные архивы — `Error::Multivolume`; регистронезависимые дубли имён в ZIP — `Error::Ambiguous` |

## 4. Адресация, связи и поисковые проекции

- **Стабильный адрес `address/1` ([schemas/v1/address.json](../../schemas/v1/address.json)):**
  ```json
  {
    "v": 1,
    "space": "01a2ac00-5c88-7055-8251-3cc7e8841053",
    "rev": "rev-id",
    "snap": "snap-id",
    "part": "sheet1",
    "ref": "sheet1-r12",
    "selector": { "cell": "F12" }
  }
  ```
- **Связи между якорями (`lib_link`):** фиксируют выравнивание при смене версий OCR (`alignment_link` 1:1, `alignment_split` 1:N, `alignment_merge` N:1) с точной метрикой `set_IoU` / `IoNew` и `certainty ∈ [0, 1]`.
- **Поисковый индекс (`srch_*`):**
  - `srch_entry` хранит текстовые фрагменты, `fs.ru_unaccent`, `fs.trgm_key` и (после миграции `012`) `PG_UNICODE_FAST`, `dict_int`, `fs.ru_tech`, `confusable_key`, `code_tokens` (`GIN fastupdate=off`), ссылаясь обратно на `(snap, ref)`.
  - `srch_part_chunk` строит перекрывающиеся окна на стыках соседних блоков внутри части (сбрасываются при встрече с запрещённым якорем).
  - `srch_observation_number` хранит нормализованные числа (`NUMERIC`), единицу измерения, исходную лексему и `dimension_group` (например, `600×400 мм`) для поиска и предметных модулей `D12` (`extensions/tz/`).

## 5. Что намеренно НЕ хранится в таблицах ядра

Предметные сущности (позиции смет, разделы, налоги, оборудование ТЗ) **не добавляются** в таблицы `lib_*`/`srch_*`. Они строятся автономными модулями в `extensions/<name>/` поверх нормализованных наблюдений, с привязкой каждого вывода к исходному `address/1`.
