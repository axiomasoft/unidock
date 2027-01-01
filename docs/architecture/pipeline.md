# Путь документа и изоляция

Каждая поставка проходит через строгий конвейер без скрытых side-effect: оригинал сохраняется до разбора, разбор выполняется в изолированном процессе, а каждый блок получает криптографическое доказательство и точный адрес.

## Сквозной поток

```mermaid
flowchart LR
    H["Хост / Агент"] -->|"host.ingest (D18)"| C["Координатор unidock"]
    C --> B["Неизменяемый blob (SHA-256)"]
    C --> W["Изолированный reader-worker"]
    W -->|"stream/1"| P["Слепок snapshot → part → block"]
    P --> O["Опциональный OCR-каскад (ocr/1)"]
    O --> P
    P --> E["Поисковый индекс + event v1"]
    E --> R["host.read / предметные модули D12"]
```

1. **Приём оригинала (`D02`, `D18`):** байты записываются в собственный неизменяемый том (`replica`), проверяются длина, SHA-256 и обратное чтение. Квитанция `host.ingest` подтверждает **только** сохранение версии; готовность содержимого проверяется отдельно через `host.read`.
2. **Проверка прав (`D04`):** до запуска чтения, на каждой странице выдачи и перед любой доставкой координатор перепроверяет `gate.epoch`, отсутствие запретов и `path_ok(rev)` по всей цепочке предков.
3. **Опись и разбор (`D17`):** отдельный процесс `reader-worker` строит `Inventory`, затем потоково отдаёт `Part`, `Block` (до 1 МиБ, сверх — сегменты) и явные `Gap`.
4. **Запечатывание слепка:** `snapshot` переходит из `building` в `sealed` только при совпадении всех доказательств `block → part.proof → End.proof`.

## Песочница `reader-worker`

Бинарник `reader-worker` (`bins/reader-worker/src/main.rs`) **не зависит** от `sqlx`, `tokio`, `reqwest`, `hyper`, `unidock-io`, `unidock-pg`, `unidock-core` и `unidock-process`:

- **Фильтр seccomp (`seccompiler`) и Landlock:** разрешён минимальный белый список системных вызовов (`read`, `write`, `mmap`, `brk`, `futex`, `clock_gettime`, `getrandom`, `exit_group` и др.); все остальные немедленно завершают процесс с **`SECCOMP_RET_KILL_PROCESS`**. Аналогично изолирован одноразовый `pdf-render-worker`.
- **Нет ФС и сети:** до входа в цикл `reader/1` проверяется, что `open("/")` завершается ошибкой и `socket(AF_INET, ...)` запрещён.
- **Приватный `memfd`:** выделяется через `memfd_create` + `fallocate` + `F_ADD_SEALS` (`F_SEAL_SEAL|F_SEAL_SHRINK|F_SEAL_GROW`) на `EXPANDED` (16 МиБ) — защита от `SIGBUS` и подмены размера при нехватке памяти.
- **Лимиты учебного профиля (`D17`):** вход ≤ 12 МиБ, один оригинал ≤ 16 МиБ, раскрытие ≤ 16 МиБ, ≤ 256 записей архива, RSS ≤ 256 МиБ, CPU и активный обмен с ридером ≤ 30 с каждый. [Ожидание координатора](../reference/reader-deadlines.md) ограничено 45 с, общий срок процесса ограничен 55 с.

## Структурная инспекция PDF и 3 состояния OCR

В `crates/readers/src/office/pdf.rs` и `crates/readers/src/office/pdf_obj/` (pure-Rust **`hayro-syntax 0.7.2`**, 12 гейтов доверия `G0–G11`, ограниченные декодеры `Flate`/`Ascii85`/`LZW`, prescan JBIG2 и `/Sig` diff) выполняется ограниченный физический обход каталога и потоков:

- **Смещённая преамбула PDF 2.0:** маркер `%PDF-` ищется в первых 1024 байтах.
- **Геометрия страницы:** наследуемые `MediaBox`, `CropBox`, `Rotate` и `UserUnit`.
- **Скрытые слои `OCG`/`OCMD`:** учитываются `/OCProperties`, `BaseState` (`ON`/`OFF`), массивы `/ON` и `/OFF`, политики `OCMD` (`AllOn`, `AnyOn`, `AnyOff`, `AllOff`) и вычисляются выражения видимости `/VE` (ISO 32000-2). Операторы скрытых слоёв не смешиваются с видимыми и учитываются отдельно в `hidden_oc_ops` / `hidden_oc_text_ops`.
- **Аннотации `/Annots`:** подсчитываются видимые и скрытые (`F & 0x22` или скрытый `/OC`), аннотации с `/Contents`, appearance stream `/AP` и вложения `FileAttachment` (`/FS`).
- **Рекурсия `Form XObject` и `Tr=3`:** обходятся вложенные формы (глубина ≤ 16), подсчитывается невидимый текст (`Tr=3`) и признак `vector_only`.
- **Векторные чертежи с заголовком:** `adapters/ocr/service/page_prep.py` не пропускает страницы с векторной графикой или аннотациями с `/AP`, даже если на странице присутствует короткий текстовый заголовок.
- **Лимит страниц:** параметризован переменной `FS_OCR_MAX_PAGES` (`1..=100000`, по умолчанию `32`; `HARD_MAX_OCR_PAGES = 100_000` в `crates/core/src/ocr_plan.rs` и `MAX_PDF_PAGES = 100_000` в `crates/readers/src/office/pdf.rs`).

Система строго различает состояния страницы (`OcrPageOutcome` + `schemas/ocr/v1/observation.json`):

| Статус | `reason` в БД | Смысл |
|---|---|---|
| `OK` | `ocr_unverified` | Страница распознана, есть слова (не подтверждено человеком) |
| `NATIVE_ONLY` | `ocr_unverified` | Чистый текстовый слой без растра, скрытого слоя и чертежей |
| `EMPTY_RENDER` | `empty_render` | Рендер прошёл, но на странице нет тёмных пикселей |
| `RENDER_FAILED` | `render_failed` | Ошибка или таймаут изолированного рендерера (`pdf-render-worker`) |
| `OCR_EMPTY` | `ocr_empty` | Рендер непустой, но OCR не извлёк ни одного слова |
| *(нет связи/таймаут)* | `ocr_unavailable` | Внешний OCR-процесс недоступен |
| *(исчерпан бюджет)* | `ocr_budget` | Превышен лимит времени/байтов слоя OCR |

## Office, TXT и архивы

- **TXT (`encoding.rs`):** детерминированное определение `UTF-8` (с/без BOM), `UTF-16LE`/`UTF-16BE` (с/без BOM), `windows-1251`, `IBM866` и `KOI8-R` поверх `encoding_rs`. Бинарные входы с управляющими байтами отклоняются с `Error::Unsupported`.
- **DOCX:** дедупликация `mc:AlternateContent` (предпочитается `Choice`, `Fallback` пропускается при наличии `Choice`), пометка `w:vanish` (`hidden: true`, `hidden_reason: "w:vanish"`), фильтрация скрытого текста в `adapters/host/projections/docx_tables.py`, рекурсивный разбор структурированных вложений `word/embeddings/*` (DOCX, XLSX, ODS, OLE2, RTF, PDF, XML) с сохранением `unsupported_layer` для непрозрачных `.bin`.
- **ODS и XLSB:** архивы OpenDocument Spreadsheet разбираются потоково в `crates/readers/src/office/ods.rs` (ODF 1.2–1.4, точные числа без `f64`, ячейки/формулы/объединения/стили); бинарные книги XLSB (BIFF12 поверх `SstArena`) читаются в `crates/readers/src/office/xlsb.rs` и `xlsb_biff12.rs`. Предметный разбор ГГЭ XML, КС-2/КС-3, GSFX и АРПС вынесен строго в `extensions/estimates/parsers/`.
- **Нейтральный ZIP+XML/TXT (`gsfx.rs`):** ядро разбирает ZIP-контейнеры с `Properties.txt`/`Data.xml`/`Data.sign` как нейтральные XML/TXT-слои без доменной семантики смет.
- **Архивы:** split ZIP (`PK\x07\x08`, `disk_number != 0`) отклоняются с `Error::Multivolume`; `adapters/batch/archives.py` группирует `.z01`, `.zip.001`, `.partN.rar`, `.rNN`, `.7z.001`, `.001` и разбирает заголовки RAR4/RAR5 (`VOLUME`). В ZIP разрешены валидные UTF-8 не-ASCII имена (бит 11 `0x0800`) с побайтовой сверкой с central directory; регистронезависимые дубли отклоняются с `Error::Ambiguous`.

## Транзакционная доставка (`D08`)

Публикация события `event v1` и создание записей доставки для каждого подписчика выполняются в **одной транзакции БД**. Поколение `head_generation` берётся под блокировкой; получатель фиксирует входящее событие и собственный эффект в локальной БД (`migrations/consumer/inbox.sql`) и возвращает независимый `ACK`. Потеря подтверждения восстанавливается через `resync`.

Подробнее о представлении форматов в БД, циклах исполнения и обучении: [Хранение сложных структур](../internals/document-representation.md) · [Процессы и механики](../internals/runtime-mechanics.md) · [Контуры обучения](../internals/learning-pipeline.md).
