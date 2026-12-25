# `extensions/estimates` — автономный предметный модуль смет (`D12`)

Отделённый от ядра `fasynthes` пакет для выделения, склейки и проверки смет поверх нормализованных наблюдений PostgreSQL 19.

- **`schema.json`** — выходной контракт `urn:fasynthes:ext:estimates:1` (подлежит отдельному согласованию со схемами БД хост-приложений, включая Agelto).
- **`model.json`** — внешний версионируемый файл начальных токенов/порогов и указателя `weights_dir` на собственные дообучаемые веса ИИ/Tesseract модуля (отдельно от общих OCR-весов ядра).
- **`module.py`** — чистый движок без зашитых предметных регулярных выражений: использует `adapters/extensions/structural.py` (сигнатуры типов колонок, `discover_arithmetic_triples`, `order_pages_structurally`), проверки `Decimal` и `DomainEscalationRequest` для передачи незнакомых таблиц агенту.
