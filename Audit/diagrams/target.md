# Предлагаемая архитектура

**Предложение.** Ничего из показанного как новое ещё не реализовано.

## Компоненты

Пунктир — новые части. Основное устройство сохраняется.

```mermaid
flowchart LR
  Host[Хост] --> Req[Поток запросов]
  Host -.-> Rebuild[Запрос пересборки]
  Req --> PG[(PostgreSQL)]
  Rebuild -.-> PG
  PG --> Drain[Поток разбора]
  Drain --> Reader[Ридер]
  Drain -.-> Class[Классификация ошибок]
  Class -.->|ошибка документа| Delay[Отсрочка или отказ]
  Class -.->|авария базы| Wait[Общее ожидание]
  PG -.-> Overlay[Отдельный слой OCR]
  Scan[Фоновая проверка оригиналов] -.-> PG
  PG -.-> Progress[Показатели продвижения]
```

## Состояния документа

```mermaid
stateDiagram-v2
  [*] --> Pending: принят
  Pending --> Building: план
  Pending --> Deferred: ошибка документа
  Building --> Deferred: есть попытки
  Deferred --> Pending: наступил срок
  Deferred --> Failed: попытки исчерпаны
  Building --> Building: новая эпоха, права подтверждены
  Building --> Revoked: документ отозван
  Building --> Sealed: успех
  Failed --> Rebuild: явный запрос
  Sealed --> Rebuild: явный запрос
  Rebuild --> Building: новый снимок
  Revoked --> [*]
```

`Revoked` предлагается хранить как `failed` с причиной `revoked`, а `Deferred` — как запись попыток, без нового состояния снимка.

## Слой OCR

```mermaid
stateDiagram-v2
  [*] --> Waiting: структура запечатана
  Waiting --> Done: страница прочитана
  Waiting --> Unavailable: движок недоступен
  Unavailable --> Waiting: явный повтор
  Done --> Superseded: выбран новый метод
```
