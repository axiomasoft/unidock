# Текущая архитектура

## Потоки и границы доверия

```mermaid
flowchart LR
  Host[Хост и расширения] -->|Unix-сокет, Wire v1| Serve[unidock serve]
  subgraph Trusted[Доверенная служба]
    Serve --> Req[Поток запросов]
    Serve --> Drain[Поток разбора]
  end
  Req -->|пробный разбор| Reader[reader-worker]
  Drain -->|reader/1| Reader
  Req --> PG[(PostgreSQL 19)]
  Drain --> PG
  Req --> Orig[(Оригиналы)]
  Drain --> Orig
  Req --> Policy[Служба политики]
  Drain --> Policy
  Drain -.->|опытный профиль| Render[pdf-render-worker]
  Render -.-> OCR[Служба OCR]
```

## Состояния документа

Красные состояния не имеют штатного выхода.

```mermaid
stateDiagram-v2
  [*] --> Pending: принят
  Pending --> Building: создан план
  Building --> Building: блок сохранён
  Building --> Sealed: все части закончены
  Building --> Failed: исчерпаны попытки
  Building --> Stuck: ошибка базы или отзыв
  Sealed --> Head: опубликован
  Head --> Superseded: выбрана другая голова
  Superseded --> Pruned: очистка
  Stuck --> Stuck: повтор
  classDef bad fill:#ffd6d6,stroke:#a00,color:#000
  class Stuck,Failed bad
```

`Stuck` — не значение в базе. Так обозначен снимок `building`, который больше не может продвинуться.

## Одна сборка

```mermaid
sequenceDiagram
  participant D as Поток разбора
  participant P as PostgreSQL
  participant R as Ридер
  D->>P: самый старый документ
  D->>P: снимок и части
  D->>P: захват части
  D->>R: оригинал и часть
  loop каждый блок
    R->>D: блок и хеш
    D->>P: проверить и сохранить
    D->>R: подтвердить
  end
  R->>D: конец и общий хеш
  D->>P: закончить часть
  D->>P: запечатать
  D->>P: переключить голову
```
