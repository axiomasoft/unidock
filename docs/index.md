---
layout: home

hero:
  name: unidock
  text: Универсальный синтез и адресуемое хранение документов
  tagline: Автономный Docker-комплект с PostgreSQL 19, который принимает файлы любого формата, полно переносит их структуру в неизменяемые слепки и явно отмечает каждый пропуск.
  actions:
    - theme: brand
      text: Введение
      link: /getting-started/introduction
    - theme: alt
      text: Быстрый старт
      link: /getting-started/quick-start
    - theme: alt
      text: Как хранятся данные
      link: /internals/database-storage

features:
  - title: Автономный Docker-комплект
    details: Два сервиса без внешней сети (Rust-координатор + PostgreSQL 19 через закрытый Unix-сокет). Подключается к любому приложению хоста без пересборки ядра.
  - title: Универсальный синтез без хардкода
    details: Ядро не знает о сметах, договорах или ТЗ. Оно сохраняет всё содержимое документа — шапки, боковики, таблицы, объединения, сноски, скрытые слои, чертежи и координаты.
  - title: Неизменяемые слепки и доказательства
    details: Каждый блок скреплён SHA-256 и цепочкой доказательств block → part → snapshot. Каждый вывод связан с точным адресом address/1 и перепроверяется по правам D04.
  - title: 5-уровневый каскад и Mondrian Cluster-LTT
    details: Гибкие схемы cpu-only, cpu-hybrid-agent и gpu-hybrid (vlm-gpu). Спорный хвост с невязкой Decimal или низким confidence точечно эскалируется как Blind-First EvidenceBundle (300–400 DPI PNG).
  - title: Подключаемые модули (D12 v2)
    details: Предметный анализ выносится в переносимые пакеты поверх БД (estimates, tz, procurement_reconcile) с четырьмя барьерами narrowing_only, PROV-DM и безрегулярным ML-стеком.
  - title: Строгая изоляция и честные пропуски
    details: reader-worker и pdf-render-worker работают под seccomp (SECCOMP_RET_KILL_PROCESS) и Landlock без сети, БД и ФС. Состояния EMPTY_RENDER, RENDER_FAILED, OCR_EMPTY, absent и 0 никогда не подменяют друг друга.
---
