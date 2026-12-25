# Запуск следующей сессии (после закрытия этапа 20 · 25.12.2026)

## Текущее состояние

- **Этапы 18, 19 и 20** ([plan/18-done-ocr.md](../18-done-ocr.md), [plan/19-done-refactor.md](../19-done-refactor.md), [plan/20-done-host.md](../20-done-host.md)) завершены и переведены в `done`.
- **Текущий этап** — [21 · Отказоустойчивость, пределы и ранняя проверка](../21-current-hardening.md).
- **Стадия проекта:** ранняя **пред-альфа** (о релизе `1.0` или альфа-выпуске речи не идёт; штатный PDF/OCR по умолчанию закрыт до независимой выборки D15 и приёмки E05).

### Что сделано в этапе 20 и рефакторингах

- **`20.1`–`20.2`:** профили Docker Compose (`deploy/profiles/{cpu-only,cpu-hybrid-agent,gpu-hybrid}.{env,yaml}`), клиентский SDK (`adapters/host/sdk.py`), сквозные тесты независимого клиента (`tests/unit/test_host_client_e2e.py`, `tests/verify/verify_host_sdk.py`).
- **`20.3`:** прямые CLI-адаптеры AGY и Codex (`adapters/providers/transports/cli_live.py`), `HybridCascadeExecutor` (`adapters/ocr/cascade/hybrid_runner.py`), замер Gradual Offloading (`tools/learning/offload.py`).
- **`20.4`:** сжатое хранение блоков `zstd1` (`D03`, `EXP-5`) в `crates/pg/src/storage/blocks.rs` и `crates/core/src/blocks.rs` с обратной совместимостью для `json1` (`target/reports/exp5-zstd1.json`).
- **`20.5`:** SSRF-безопасный прямой HTTP (`D00`, `NT-01`–`NT-02`) с чистой политикой в `crates/core/src/net_policy.rs` и тонким адаптером с DNS-пиннингом в `crates/io/src/portal.rs`.
- **`20.6`:** HTTPS-транспорты моделей (`OpenAIResponsesTransport` с `store=false`, `AnthropicTransport`, `CompatibleVllmTransport`, `max_retries=0`, `VisionCanary`) и сверка `USD-8` (`adapters/providers/billing.py`).
- **`20.7`–`20.9`:** консолидированная миграция [migrations/pg19/011_stage20_schema.sql](../../migrations/pg19/011_stage20_schema.sql) (неизменяемые `001..010` не тронуты): русский (`ru_unaccent`), триграммный (`pg_trgm` / `trgm_key` под `LC_CTYPE=C`) и числовой поиск (`observation_number`), `part_search_chunk`, `tenant_blob`, реестр D12 (`extension_registration`, `policy_history`, `rollback_policy` с повышением `epoch`), `UNLOGGED ocr_staging`, партиционированный `search_entry_stage`, `NOT VALID` → `VALIDATE CONSTRAINT`, `#[serde(flatten)]` (`crates/model/src/extensible.rs`).
- **`20.10`:** формат `reference-snapshot/1` (`schemas/eval/reference-snapshot-v1.json`), конвейер `silver → gold` и двухуровневый компаратор (`tools/eval/{snapshots,silver_to_gold,comparator}.py`).
- **`20.11` и архитектурная чистота:**
  - Чистая логика вынесена в `crates/core/src/{blocks,build,extensions,local,net_policy,numbers,ocr_plan,projection,routing}.rs`.
  - Реорганизованы пакеты `adapters/ocr/{engines,layout,cascade,pipeline}/`, `adapters/host/projections/`, `adapters/providers/transports/`, `benchmarks/{corpus,office,ocr,storage}/`, `tests/{unit,verify}/`, `crates/pg/src/{storage,catalog,policy}/`.
  - Конкретные предметные модули вынесены из ядра в верхнеуровневый `extensions/{estimates,tz}/` (`schema.json`, `model.json`, `seed.sql`, без хардкода регексов). В `adapters/extensions/` остался только предметно-нейтральный SDK.
  - Сиды разделены: предметно-нейтральный `migrations/seeds/001_policy_baseline.sql` + опциональные `extensions/*/seed.sql` + раннер `ops/seed.py` (с живой проверкой идемпотентности в `tests/unit/test_installation.py`).
  - Границы в [tests/unit/test_package_boundary.py](../../tests/unit/test_package_boundary.py) запрещают ссылки на `extensions/` и утечки `estimates_domain`/`tz_domain` в ядро (`crates/`, `bins/`, `adapters/`, `ops/`, `migrations/pg19/`, `migrations/seeds/`).

## Приоритеты следующей сессии

1. **Изучить существующую реализацию смет в Agelto** (схемы БД, первичные условия, реальные структуры данных и правила) для развития независимого модуля `extensions/estimates/` и подготовки обучения его собственных моделей — без хардкода регексов и костылей в коде.
2. Последовательно выполнять задачи **этапа 21** ([plan/21-current-hardening.md](../21-current-hardening.md), `21.1`–`21.8`):
   - `21.1` · Чистая сборка и цикл эксплуатации;
   - `21.2` · Боевые лимиты `D17`, `PackageQuota`, SST-арена `E01`, PDF 500 стр., `cgroup v2`, `reap()`, backpressure `P0`–`P3`, метрики;
   - `21.3` · `E14` (`D13`), `EXP-1`, `E06`, crypto-shredding и DR-проверки;
   - `21.4` · Репетиция `G13` на разнесённых контейнерах;
   - `21.5` · `cargo audit` / `cargo deny`, лицензии / 152-ФЗ, `proptest`, `insta`, 4-сторонний аудит таблиц;
   - `21.6` · Закрытая проверка `D15` (`Krippendorff α ≥ 0.800`, cluster bootstrap, Clopper-Pearson, Needleman-Wunsch aligned F1);
   - `21.7` · Телеметрия эффективности для хостов;
   - `21.8` · Сводка готовности и ограничений (пред-альфа).

## Обязательные правила и проверки

1. В начале и конце работы проверять `python3 -B ops/scratch.py status`. Все временные файлы хоста — только в локальном `tmp/` (`ops/scratch.py run` / `Scratch()`).
2. Не создавать корневой `reports/`, не возвращать `integrations/`, `engines/darkline/`, `research/`; разовые отчёты писать в `target/reports/`.
3. Не менять неизменяемые файлы: `migrations/pg19/001..010`, `schemas/SHA256SUMS`, `benchmarks/baseline/SHA256SUMS`, `crates/pg/sql/statements.sql`.
4. Не ломать границы из `tests/unit/test_package_boundary.py`; предметные модули — только в `extensions/<name>/` с внешними схемами/моделями и собственными `seed.sql`.
5. Все новые ошибки Rust оформлять через `fasynthes_model::Error`.
6. Обязательные проверки после изменений: `cargo fmt --all --check`, `cargo clippy --locked --offline --workspace --all-targets --all-features -- -D warnings`, `./tests/verify.sh`, `./tests/verify-integration.sh`, `./tests/verify-search.sh`, `./tests/verify-eval.sh`, `python3 -B -m tests.check_repo`, `python3 -B -m tests.check_decisions`, `python3 -B -m unittest discover -s tests -p 'test_*.py'`, `sha256sum --quiet -c schemas/SHA256SUMS && (cd benchmarks/baseline && sha256sum --quiet -c SHA256SUMS) && (cd migrations/pg19 && sha256sum --quiet -c SHA256SUMS)`.
