---
layout: home

hero:
  name: fasynthes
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
  - title: 5-уровневый каскад и Conformal Risk Control
    details: Гибкие схемы cpu-only, cpu-hybrid-agent и gpu-hybrid. Спорный хвост с невязкой Decimal или низким confidence точечно эскалируется как EvidenceBundle (300–400 DPI PNG).
  - title: Подключаемые модули (D12)
    details: Предметный анализ выносится в переносимые пакеты поверх БД (модуль смет, модуль ТЗ и др.) с собственными дообучаемыми моделями и оркестрацией агентом.
  - title: Строгая изоляция и честные пропуски
    details: reader-worker работает под seccomp/Bubblewrap без сети, БД и ФС. Состояния EMPTY_RENDER, RENDER_FAILED, OCR_EMPTY, absent и 0 никогда не подменяют друг друга.
---
