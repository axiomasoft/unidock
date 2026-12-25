# Телеметрия эффективности для хост-приложений (`host-telemetry/1`)

[Документация](../README.md) · [Схема `telemetry-v1.json`](../../schemas/host/v1/telemetry-v1.json) · [Подключение хоста](host-integration.md) · [Сводка готовности](../reference/readiness.md)

Пакет `fasynthes` выгружает только **агрегированные показатели без ПДн и исходного текста**, чтобы любой подключаемый хост мог на своей стороне рассчитать экономику повторной обработки, реальный порог окупаемости `r*` и стоимость принятого документа (`CPA`).

## Формат выгрузки

Контракт описан JSON Schema Draft 2020-12: [schemas/host/v1/telemetry-v1.json](../../schemas/host/v1/telemetry-v1.json) (`$id: urn:fasynthes:host:telemetry:1`). Расчёт и валидация реализованы в [tools/eval/telemetry.py](../../tools/eval/telemetry.py).

| Поле | Тип | Формула / смысл |
|---|---|---|
| `schema` | const | `"host-telemetry/1"` |
| `window_start`, `window_end` | string | Границы окна наблюдения (ISO-8601 UTC) |
| `N` | integer | Общее число поступлений документов в окне |
| `unique_sha_count` | integer | Число уникальных исходников по SHA-256 |
| `unique_family_count` | integer | Число независимых семейств (`family_id`) |
| `c_rev` | number | Средняя длина цепочки ревизий на семейство: `Σ |revs(f)| / unique_family_count` |
| `r_sha` | number | Доля точных дублей по SHA-256: `1 − unique_sha_count / N` |
| `r_fam` | number | Доля повторов на уровне семейства: `1 − unique_family_count / N` |
| `originals_bytes` | integer | Суммарный объём принятых оригиналов (байт) |
| `stored_bytes` | integer | Фактический объём хранения на диске (байт) |
| `disk_expansion_ratio` | number | Коэффициент расширения диска: `stored_bytes / originals_bytes` |
| `r_star` | number \| null | Порог окупаемости `r*` (вычисляется хостом по своим тарифам) |
| `cpa_usd8` | integer \| null | Стоимость одного принятого документа в `USD-8` |

## Расчёт на стороне хоста

При фиксированной инфраструктурной стоимости `F` на окно из `N` документов, цене нового разбора `C_new`, цене повторного/инкрементального разбора `C_repeat` и прежней базовой стоимости документа `C_base`:

```text
F / N + (1 - r*) · C_new + r* · C_repeat = C_base
r* = (F / N + C_new - C_base) / (C_new - C_repeat)
```

Если фактическая доля повторов (`r_sha` или `r_fam`) превышает `r*`, пакет окупается на данном потоке. Стоимость принятого документа рассчитывается в целочисленных единицах `USD-8` (`1 USD = 10^8`):

```text
CPA_usd8 = round(total_spend_usd8 / accepted_docs)
```

## Границы приватности

- В `host-telemetry/1` запрещены дополнительные поля (`additionalProperties: false`).
- Не включаются имена файлов, фрагменты текста, хэши отдельных клиентов, ключи доступа и содержимое оценок.
- Проверка примера: `python3 -B -m tools.eval.telemetry`.
