---
name: unidock-core-dev
description: >-
  Implements and modifies core unidock components: Rust crates (crates/, bins/),
  PostgreSQL 19 migrations (migrations/pg19/), shipped schemas (schemas/), and
  pure Python core packages (adapters/, ops/, tools/). Enforces core neutrality,
  reader-worker sandboxing, immutable migrations, SHA256SUMS integrity, and
  ops/scratch.py temp hygiene.
---

# unidock Core Developer

## Область применения
Используй при правках в `crates/`, `bins/`, `migrations/`, `schemas/`, `adapters/`, `ops/`, `tools/`, `deploy/`. Для предметных модулей в `extensions/` используй `unidock-extension-dev`.

## Обязательные правила перед правками
1. **Нейтральность ядра:** проверяй, что в `crates/`, `bins/`, `adapters/`, `ops/`, `tools/`, `migrations/`, `benchmarks/` нет хост- и доменного хардкода (Agelto, сметных/ТЗ-регексов, НДС, заголовков/полей смет, ссылок на `extensions/` или `integrations/`). Запрещено переносить предметные константы из `adapters/` в `benchmarks/` или `tools/` — предметные данные живут только в `extensions/<name>/`.
2. **Песочница `reader-worker`:** не добавляй в зависимости `unidock-reader-worker` крейты `sqlx`, `tokio`, `reqwest`, `hyper`, `unidock-io`, `unidock-pg`, `unidock-core`, `unidock-process`.
3. **Неизменяемые миграции и схемы:**
   - Файлы `migrations/pg19/001..010` не редактировать — изменения только новой миграцией `NNN_name.sql` с доменным префиксом (`lib_`, `wrk_`, `pol_`, `hst_`, `srch_`, `rev_`) и записью в `migrations/pg19/SHA256SUMS`.
   - Схемы `schemas/host/v1/{host-ingest,host-response,host-read}.json` и `schemas/v1/address.json` закреплены по SHA-256 в `tests/unit/test_package_boundary.py`. Ломающее изменение требует новой версии схемы.
4. **Lock-файл OCR:** перед правкой файлов из `adapters/ocr/` проверь `engines/ocr/method.lock` — их хэши сверяются тестом `test_method_lock_clean_and_valid`.
5. **Чистый Python:** в `adapters/` и `tools/` запрещены `.json`, `.sql`, `.lock` и `sys.path.insert`. Все данные/схемы живут в `schemas/` или `engines/`.
6. **Модульность и временные файлы:** держи файлы `<= 450–500` строк; на хосте используй только локальный `tmp/` через `python3 -B ops/scratch.py run ...` или `with Scratch() as folder:`.

## Проверка перед завершением
- Python: `python3 -B -m tests.check_repo`, `python3 -B -m unittest tests.unit.test_package_boundary` и точечные тесты затронутого модуля.
- Rust (если менялись `crates/` или `bins/`): `cargo fmt --all --check`, `cargo clippy --locked --offline -p <crate> --all-targets -- -D warnings`, `cargo test --locked --offline -p <crate>`.
- Заверши проверкой `python3 -B ops/scratch.py status`.
- Архитектурные решения обновляй в тематических страницах `docs/` (не создавай `DECISIONS.md`).
