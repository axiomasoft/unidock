# Каталог сценариев

Каталог описывает, что система делает сейчас и что должна делать. Сценарии со словом «Опыт» выполнены в аудите на настоящей службе.

## Как отобраны сценарии

- **Классы эквивалентности** — по одному представителю на семейство форматов и вид повреждения.
- **Границы** — пороги очереди, размера, глубины и числа записей.
- **Переходы состояний** — каждый переход документа с остановом до и после него.
- **Отказы зависимостей** — база, политика, диск, ридер, OCR.
- **Сочетания** — пары, где второй сбой мешает обработать первый.

## Что не покрыто

Полное произведение форматов, повреждений и моментов сбоя не проверялось. Не запускались OCR, Docker и восстановление на другом узле. Остаётся риск неизвестных сочетаний; поэтому для нераспознанной ошибки задано общее правило в [SCN-0309](recovery-and-combinations.md#scn-0309).

## Список

| ID | Сценарий | Доказательство | Находки |
|---|---|---|---|
| [SCN-0001](formats.md#scn-0001) | Пустой файл или пустой ZIP | Опыт | [AUD-0017](../findings/operations-and-quality.md#aud-0017) |
| [SCN-0002](formats.md#scn-0002) | Расширение отсутствует или не совпадает с содержимым | Опыт | — |
| [SCN-0003](formats.md#scn-0003) | Усечённый или повреждённый контейнер | Опыт | [AUD-0017](../findings/operations-and-quality.md#aud-0017) |
| [SCN-0004](formats.md#scn-0004) | Неподдерживаемая или смешанная кодировка | Опыт | [AUD-0005](../findings/formats-and-input.md#aud-0005) |
| [SCN-0005](formats.md#scn-0005) | ODS или XLSB с данными | Опыт | [AUD-0004](../findings/formats-and-input.md#aud-0004), [AUD-0006](../findings/queue-and-lifecycle.md#aud-0006) |
| [SCN-0006](formats.md#scn-0006) | Одна неверная ячейка на листе | Опыт | [AUD-0016](../findings/formats-and-input.md#aud-0016) |
| [SCN-0007](formats.md#scn-0007) | PDF на ридере по умолчанию | Опыт | [AUD-0018](../findings/formats-and-input.md#aud-0018), [AUD-0030](../findings/formats-and-input.md#aud-0030) |
| [SCN-0008](formats.md#scn-0008) | Чрезмерная распаковка и вложенность | Опыт (глубина); тесты (ZIP) | [AUD-0017](../findings/operations-and-quality.md#aud-0017) |
| [SCN-0009](formats.md#scn-0009) | ZIP из документов, ODT | Опыт | — |
| [SCN-0010](formats.md#scn-0010) | Повёрнутые, пустые и повторные страницы | Код; часть модульных тестов | [AUD-0013](../findings/ocr-and-ml.md#aud-0013), [AUD-0014](../findings/ocr-and-ml.md#aud-0014) |
| [SCN-0011](formats.md#scn-0011) | Конфликт формулы и сохранённого значения | Тесты и код | — |
| [SCN-0012](formats.md#scn-0012) | Встроенный объект неизвестного типа | Код, выборочно | [AUD-0016](../findings/formats-and-input.md#aud-0016) |
| [SCN-0101](lifecycle.md#scn-0101) | Перегрузка в момент запуска | Опыт | [AUD-0003](../findings/queue-and-lifecycle.md#aud-0003), [AUD-0007](../findings/queue-and-lifecycle.md#aud-0007) |
| [SCN-0102](lifecycle.md#scn-0102) | Отзыв во время сборки другого документа | Опыт, дважды | [AUD-0001](../findings/queue-and-lifecycle.md#aud-0001), [AUD-0002](../findings/queue-and-lifecycle.md#aud-0002) |
| [SCN-0103](lifecycle.md#scn-0103) | Документ, который база не принимает | Опыт | [AUD-0001](../findings/queue-and-lifecycle.md#aud-0001) |
| [SCN-0104](lifecycle.md#scn-0104) | Отзыв документа во время его сборки | Опыт | [AUD-0002](../findings/queue-and-lifecycle.md#aud-0002) |
| [SCN-0105](lifecycle.md#scn-0105) | Повтор той же доставки | Тесты `host_ingest` | — |
| [SCN-0106](lifecycle.md#scn-0106) | Тот же ключ, другие байты | Тесты | — |
| [SCN-0107](lifecycle.md#scn-0107) | Обновление ридера | Опыт | [AUD-0006](../findings/queue-and-lifecycle.md#aud-0006) |
| [SCN-0108](lifecycle.md#scn-0108) | Индексация при постоянном приёме | Код | [AUD-0015](../findings/data-and-storage.md#aud-0015) |
| [SCN-0201](recovery-and-combinations.md#scn-0201) | Останов после записи блока, до конца части | Тесты `restart`, `dst_failpoints` | — |
| [SCN-0202](recovery-and-combinations.md#scn-0202) | Итог фиксации в базе неизвестен | Тесты и код SDK | — |
| [SCN-0203](recovery-and-combinations.md#scn-0203) | Оригинал временно недоступен | Опыт | [AUD-0009](../findings/data-and-storage.md#aud-0009) |
| [SCN-0204](recovery-and-combinations.md#scn-0204) | Процесс ридера убит трижды | Опыт | [AUD-0006](../findings/queue-and-lifecycle.md#aud-0006), [AUD-0017](../findings/operations-and-quality.md#aud-0017) |
| [SCN-0205](recovery-and-combinations.md#scn-0205) | Политика или журнал недоступны | Тесты `access` | — |
| [SCN-0206](recovery-and-combinations.md#scn-0206) | Восстановление из старой копии | Код и тесты `retention_dr` | [AUD-0021](../findings/data-and-storage.md#aud-0021) |
| [SCN-0301](recovery-and-combinations.md#scn-0301) | Ошибка разбора и недоступная база одновременно | Код | [AUD-0001](../findings/queue-and-lifecycle.md#aud-0001) |
| [SCN-0302](recovery-and-combinations.md#scn-0302) | Снимок готов, процесс остановлен до смены головы | Тесты `restart` | — |
| [SCN-0303](recovery-and-combinations.md#scn-0303) | OCR неполон, резервного движка нет | Код | [AUD-0013](../findings/ocr-and-ml.md#aud-0013) |
| [SCN-0304](recovery-and-combinations.md#scn-0304) | Отмена во время изменения состояния | Тесты, код | [AUD-0006](../findings/queue-and-lifecycle.md#aud-0006) |
| [SCN-0305](recovery-and-combinations.md#scn-0305) | Диск заполнен во время восстановления | Код | [AUD-0003](../findings/queue-and-lifecycle.md#aud-0003), [AUD-0022](../findings/data-and-storage.md#aud-0022) |
| [SCN-0306](recovery-and-combinations.md#scn-0306) | Повтор доставки во время восстановления | Тесты приёма и запуска, по отдельности | — |
| [SCN-0307](recovery-and-combinations.md#scn-0307) | Новая модель и сохранённые результаты старой | Код | [AUD-0006](../findings/queue-and-lifecycle.md#aud-0006), [AUD-0013](../findings/ocr-and-ml.md#aud-0013) |
| [SCN-0308](recovery-and-combinations.md#scn-0308) | Разбор успешен, проверка не подтвердила результат | Тесты `review`, код | [AUD-0012](../findings/ocr-and-ml.md#aud-0012) |
| [SCN-0309](recovery-and-combinations.md#scn-0309) | Неизвестная ошибка | Опыт | [AUD-0001](../findings/queue-and-lifecycle.md#aud-0001), [AUD-0007](../findings/queue-and-lifecycle.md#aud-0007), [AUD-0017](../findings/operations-and-quality.md#aud-0017) |
