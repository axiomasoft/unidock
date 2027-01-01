# Рецепты воспроизведения

Рецепты описывают опыты аудита на коммите `d60a68c`. Выполняйте их только на одноразовой базе.

## Интеграционные тесты

Сценарий `tests/cluster.sh` поднимает PostgreSQL 19 в Docker и передаёт команде нужные переменные. Сначала соберите ридер:

```bash
cargo build --release --offline --locked --workspace
```

Затем запустите один набор:

```bash
FS_READER_SHA=$(sha256sum target/release/reader-worker | cut -d' ' -f1) tests/cluster.sh cargo test --release --offline --locked -p unidock-cli --features lab --test restart -- --nocapture --test-threads=1
```

В среде аудита Docker не было: те же наборы запускались с отдельной PostgreSQL 19.0. Команда выше взята из `deep-checks.yml` и в аудите не выполнялась.

Новые тесты очереди уместны рядом с `queue_observability.rs` и `restart.rs` в `bins/unidock/tests/`. Они должны вызывать рабочую логику очереди: тест одной функции `build` эти дефекты не покажет.

## AUD-0001: вредный XLSB

Создаёт минимальную книгу. Слово `NUL` в имени заменяется символом U+0000.

```python
import struct
import sys
import zipfile


def size(n):
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def rec(n, body=b""):
    kind = bytes([n]) if n < 128 else bytes([(n & 0x7F) | 0x80, n >> 7])
    return kind + size(len(body)) + body


def text(s):
    raw = s.encode("utf-16-le")
    return struct.pack("<I", len(raw) // 2) + raw


path, name = sys.argv[1], sys.argv[2].replace("NUL", "\0")
book = rec(131) + rec(143) + rec(156, struct.pack("<II", 0, 1) + text("rId1") + text(name)) + rec(144) + rec(132)
sheet = (
    rec(129) + rec(145)
    + rec(0, struct.pack("<IIHBBBI", 0, 0, 300, 0, 0, 0, 0))
    + rec(5, struct.pack("<IId", 0, 0, 42.5))
    + rec(6, struct.pack("<II", 1, 0) + text("текст"))
    + rec(146) + rec(130)
)
doc = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
pkg = "http://schemas.openxmlformats.org/package/2006"
with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
    z.writestr("[Content_Types].xml", f'<Types xmlns="{pkg}/content-types"><Override PartName="/xl/workbook.bin" ContentType="application/vnd.ms-excel.sheet.binary.macroEnabled.main"/><Override PartName="/xl/worksheets/sheet1.bin" ContentType="application/vnd.ms-excel.worksheet"/></Types>')
    z.writestr("_rels/.rels", f'<Relationships xmlns="{pkg}/relationships"><Relationship Id="r1" Target="xl/workbook.bin" Type="{doc}/officeDocument"/></Relationships>')
    z.writestr("xl/workbook.bin", book)
    z.writestr("xl/_rels/workbook.bin.rels", f'<Relationships xmlns="{pkg}/relationships"><Relationship Id="rId1" Type="{doc}/worksheet" Target="worksheets/sheet1.bin"/></Relationships>')
    z.writestr("xl/worksheets/sheet1.bin", sheet)
```

1. Отправьте книгу с именем листа `aNULb`.
2. Отправьте три обычных текстовых файла.
3. Через 8 секунд проверьте состояния.

**Сейчас:** книга остаётся `building`, у текстов нет снимков, в журнале повторяется `queue refused reason=Unavailable`.

**После [TASK-0002](../20-implementation-roadmap.md#task-0002):** три текста `sealed`. Книга может ждать с отсрочкой.

## AUD-0001 и AUD-0002: отзыв во время сборки

1. Отправьте маленький документ `a` и дождитесь `sealed`.
2. Отправьте XLSX с десятками тысяч строк и дождитесь первых блоков.
3. Отзовите `a`: `unidock revoke local/document/a/1`.
4. Отправьте маленький документ. Подождите **больше 5 секунд**, затем отправьте ещё три.

Пауза обязательна: в первые 5 секунд действует отсрочка, и дефект не виден.

**Сейчас:** большой документ `building`, последние три без снимков. Эпоха задания — 1, общая — 2. Перезапуск и `reconcile` не помогают.

**После [TASK-0002](../20-implementation-roadmap.md#task-0002):** последние три `sealed`, большой документ всё ещё `building`.

**После [TASK-0006](../20-implementation-roadmap.md#task-0006):** большой документ тоже завершён.

## AUD-0002: отзыв самого документа

Повторите опыт, но отзовите собираемый документ. Затем вызовите `register` с другим ридером.

**Сейчас:** `Error: incomplete` при каждом вызове.

## AUD-0003: запуск с длинной очередью

1. Накопите не меньше 103 ожидающих документов. Например, сначала отправьте большой XLSX, затем маленькие тексты.
2. Остановите службу через `SIGKILL` и запустите снова.
3. Наблюдайте 20 секунд.

**Сейчас:** число не меняется, в журнале `queue shed priority=P2 pressure=0.80`.

Если не останавливать службу, очередь разбирается сама: это не опровергает дефект.

## AUD-0004: ODS и XLSB

Создайте книгу генератором выше с именем `Лист` и ODS с одной заполненной ячейкой. Соберите обе.

**Сейчас:** приём успешен, сборка трижды завершается ошибкой `cell`, затем `failed/reader_failed`. ODS без ячеек собирается и дефект не показывает.

## AUD-0005: кодировки

Сохраните `Prüfung der Größe` в Latin-1, короткий японский текст в Shift-JIS и русский UTF-8 с одним байтом из windows-1251.

**Сейчас:** все три `sealed` без пропусков, текст искажён.

## AUD-0009: временно пропавший оригинал

Переместите файл оригинала, выполните любой запрос, верните файл и вызовите `verify-store`.

**Сейчас:** реплика остаётся `lost`, ответ — `originals`.
