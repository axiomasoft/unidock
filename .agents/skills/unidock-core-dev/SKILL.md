---
name: unidock-core-dev
description: >-
  Implements and modifies core unidock components: Rust crates (crates/, bins/),
  PostgreSQL 19 migrations (migrations/pg19/), shipped schemas (schemas/), and
  pure Python core packages (adapters/, ops/, tools/). Enforces core neutrality,
  worker sandboxing, immutable migrations, SHA256SUMS integrity, contract purity,
  and ops/scratch.py temp hygiene.
---

# unidock Core Developer

## Область применения
Используй при правках в `crates/`, `bins/`, `migrations/`, `schemas/`, `adapters/`, `ops/`, `tools/`, `deploy/`. Для предметных модулей в `extensions/` используй `unidock-extension-dev`.

## Обязательные правила
1. **Нейтральность ядра:** в `crates/`, `bins/`, `adapters/`, `ops/`, `tools/`, `migrations/`, `benchmarks/` запрещён хост- и доменный хардкод и ссылки на `extensions/`. Предметная логика и правила живут только в `extensions/<name>/`.
2. **Песочницы воркеров:** в `reader-worker` и `pdf-render-worker` (`seccomp` + Landlock) не добавлять зависимости на БД, сеть и ядро (`sqlx`, `tokio`, `reqwest`, `hyper`, `unidock-io`, `unidock-pg`, `unidock-core`, `unidock-process`).
3. **Неизменяемые миграции и схемы:**
   - Существующие миграции в `migrations/pg19/` не редактировать — изменения только новой миграцией `NNN_name.sql` с префиксом (`lib_`, `wrk_`, `pol_`, `hst_`, `srch_`, `rev_`) и обновлением `migrations/pg19/SHA256SUMS`.
   - Закреплённые `v1`-схемы не ломать; ломающее изменение требует новой версии схемы и обновления `schemas/SHA256SUMS`.
4. **Lock-файл OCR и статус эталонов:** при правке файлов из `adapters/ocr/` проверяй `engines/ocr/method.lock`. Машинный вывод всегда остаётся в статусе `silver` до явного подтверждения человеком (`gold_verified`).
5. **Чистый Python и слой провайдеров:** в `adapters/` и `tools/` запрещены `.json`, `.sql`, `.lock` и `sys.path.insert`. Все JSON Schema живут только в `schemas/`; инлайновые словари JSON Schema в `.py` запрещены. Внешние CLI/VLM-провайдеры вызываются только через `adapters/providers/` (`AgentFacade` / `ToolsConfig`), без прямых вызовов CLI вне этого слоя.
6. **Модульность и временные файлы:** держи файлы `<= 450–500` строк (новые/рефакторимые функции `<= 90` строк и `<= 12` веток `if`); на хосте используй только локальный `tmp/` через `ops/scratch.py` (`Scratch`), не системный `/tmp`.
7. **Реестровая расширяемость (без ad-hoc костылей):** не добавляй хардкод конкретных глифов/единиц, магические пороги в `if`-лестницы, дубли парсеров (`Decimal`, `mixed_script`, `token_cut_ratio`, flood-fill CC, `InferenceSession`) или глобальные кэши моделей в обход `EngineRegistry`. Продуктовую логику OCR (сборка, арбитраж чтений, консенсус ориентации) размещай в `adapters/ocr/`, а не в `benchmarks/`. Любое изменение формата записей `local.observe()` проверяй на совместимость с `bins/unidock/src/ocr.rs` и полноту `engines/ocr/method.lock`.

## Проверка перед завершением
- Python: `python3 -B -m tests.check_repo`, `python3 -B -m unittest tests.unit.test_package_boundary` и точечные тесты затронутого модуля.
- Rust (если менялись `crates/` или `bins/`): `cargo fmt --all --check`, `cargo clippy --locked --offline -p <crate> --all-targets -- -D warnings`, `cargo test --locked --offline -p <crate>`.
- Заверши проверкой `python3 -B ops/scratch.py status`.
