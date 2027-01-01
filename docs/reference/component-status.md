# Реестр таблиц и крейтов

[Документация](../README.md) · [Миграции и контракты](schemas.md) · [Готовность профилей](readiness.md)

**Действует** означает, что есть потребитель в указанном контуре. Это может быть функция SQL, операторская команда или отдельный профиль. Например, работающий контроль удержаний не означает разрешения на удаление оригиналов.

**Заготовка** означает, что есть DDL, библиотечный интерфейс или испытание, но нет подтверждённого применения в штатной обработке службой. **Устарело** относится к объектам, сохранённым ради совместимости после замены. По решению OQ-08 все заготовки остаются в резерве без срока ввода. Действующие связи внутри SQL учитываются даже при отсутствии прямого обращения из Rust или Python.

Для каждой логической таблицы указана одна точка использования. Секции наследуют описание родительской таблицы. Временные таблицы установщика живут только в его сеансе. Для Rust единицей учёта служит пакет Cargo, включая отдельный клиент. При добавлении таблицы или пакета внесите строку в этот реестр и запустите `python3 -B -m tests.check_repo`. Проверка сверяет имена с DDL и манифестами Cargo, проверяет метки и ссылки. При ревью проверьте, где именно вызывается приведённый код.

## Библиотека и хранение

| Объект | Статус | Потребитель или область проверки |
|---|---|---|
| `fs.lib_gate` | действует | [Проверка эпохи и состояния PITR](../../crates/pg/src/gate.rs) |
| `fs.lib_audit` | действует | [Регистрация повторной доставки](../../crates/pg/src/catalog/host_refs.rs) |
| `fs.lib_blob` | действует | [Сопоставление квитанции и оригинала](../../crates/pg/sql/binding.sql) |
| `fs.lib_tenant_blob` | заготовка | [Отдельная начальная привязка seed_tenant_blob](../../crates/pg/src/policy/seed.rs) |
| `fs.lib_replica` | действует | [Выбор доступной копии для чтения](../../crates/pg/sql/next.sql) |
| `fs.lib_document` | действует | [Проверка области чтения](../../crates/pg/sql/scope.sql) |
| `fs.lib_revision` | действует | [Проверка версии и прав](../../crates/pg/sql/resolve.sql) |
| `fs.lib_acquisition` | действует | [Построение очереди pending_read](../../migrations/pg19/024_pending_read.sql) |
| `fs.lib_tag` | действует | [Метки документа при отборе](../../crates/pg/sql/scope.sql) |
| `fs.lib_handler` | действует | [Проверка активного ридера при начале сборки](../../crates/pg/src/storage/blocks/write.rs) |
| `fs.lib_snapshot` | действует | [Начало и запечатывание сборки](../../crates/pg/src/storage/blocks/write.rs) |
| `fs.lib_head` | действует | [Выбор снимка для host.read](../../crates/pg/src/storage/host_read.rs) |
| `fs.lib_part` | действует | [Просмотр частей через host.read](../../crates/pg/src/storage/host_read.rs) |
| `fs.lib_block` | действует | [Чтение содержимого](../../crates/pg/src/storage/blocks/read.rs) |
| `fs.lib_anchor` | действует | [Разрешение адреса](../../crates/pg/src/storage/blocks/read.rs) |
| `fs.lib_ocr_page` | действует | [Ответы опытного OCR по странице и методу](../../crates/pg/src/ocr.rs) |
| `fs.lib_link` | заготовка | [Библиотечная запись и обход цепочек связей](../../crates/pg/src/storage/ir/links.rs) |
| `fs.lib_migration_item` | заготовка | [Подготовленные запросы переноса документов](../../crates/pg/sql/statements.sql) |
| `fs.lib_resource_pool` | действует | [Изменение квот источника](../../crates/pg/src/storage/usage.rs) |
| `fs.lib_allocation` | действует | [Поиск незавершённых выделений места](../../bins/unidock/src/service/mod.rs) |
| `fs.lib_ir_node` | заготовка | [Библиотечный граф, insert_node](../../crates/pg/src/storage/ir/graph.rs) |
| `fs.lib_ir_edge` | заготовка | [Библиотечный граф, insert_edge](../../crates/pg/src/storage/ir/graph.rs) |
| `fs.lib_ir_overlay` | заготовка | [Библиотечные слои, append_overlay](../../crates/pg/src/storage/ir/overlay.rs) |
| `fs.lib_ir_raster_ref` | действует | [Ссылки на растры в профиле обработки страниц](../../crates/pg/src/storage/pages/mod.rs) |
| `fs.lib_summary_blob` | заготовка | [Сжатая сводка, put_summary_blob](../../crates/pg/src/storage/ir/summary.rs) |
| `fs.lib_page_summary` | заготовка | [Сводка страницы, upsert_page_summary](../../crates/pg/src/storage/ir/summary.rs) |

## Очередь, анализ и события

| Объект | Статус | Потребитель или область проверки |
|---|---|---|
| `fs.wrk_run` | действует | [Локальный анализ](../../crates/pg/src/local/mod.rs) |
| `fs.wrk_request` | действует | [Идемпотентность open_run](../../migrations/pg19/016_snapshot_lifecycle_gc.sql) |
| `fs.wrk_job` | действует | [Возврат просроченных аренд](../../crates/pg/src/catalog/queue.rs) |
| `fs.wrk_first_read` | действует | [Ревизии в очереди первичного чтения](../../migrations/pg19/024_pending_read.sql) |
| `fs.wrk_read_retry` | действует | [Отсрочка отказавших ревизий](../../crates/pg/sql/next.sql) |
| `fs.wrk_rebuild` | действует | [Явные запросы пересборки и прежняя голова](../../crates/pg/src/rebuild.rs) |
| `fs.wrk_input` | действует | [Входы локального анализа](../../crates/pg/src/local/mod.rs) |
| `fs.wrk_dependency` | действует | [Порядок обработки окон](../../crates/pg/src/local/mod.rs) |
| `fs.wrk_wallet` | действует | [Резервирование лимита в reserve](../../migrations/pg19/008_analysis_tx.sql) |
| `fs.wrk_attempt` | действует | [Ограничение повторной выдачи задания](../../crates/pg/src/catalog/queue.rs) |
| `fs.wrk_observation` | действует | [Подсчёт вызовов](../../crates/pg/sql/metrics.sql) |
| `fs.wrk_ledger` | действует | [Проводки reserve, close_bill и adjust](../../migrations/pg19/008_analysis_tx.sql) |
| `fs.wrk_outcome` | действует | [Результаты анализа](../../crates/pg/src/local/persist.rs) |
| `fs.wrk_candidate` | действует | [Предложения обработчика](../../crates/pg/src/local/persist.rs) |
| `fs.wrk_evidence` | действует | [Основания предложений](../../crates/pg/src/local/persist.rs) |
| `fs.wrk_verdict` | действует | [Решения по предложениям](../../crates/pg/src/local/persist.rs) |
| `fs.wrk_subscriber` | действует | [Проверка подписки при доставке](../../crates/pg/sql/application.sql) |
| `fs.wrk_event` | действует | [События сборки](../../crates/pg/src/storage/blocks/write.rs) |
| `fs.wrk_delivery` | действует | [Выбор события для подписчика](../../crates/pg/src/catalog/delivery.rs) |
| `fs.wrk_ocr_staging` | заготовка | [Очистка при исключении данных из обучения, без штатной записи результатов OCR](../../tools/learning/unlearning.py) |

## Политики и исправления

| Объект | Статус | Потребитель или область проверки |
|---|---|---|
| `fs.pol_version` | действует | [Инициализация политики](../../crates/pg/src/policy/bootstrap.rs) |
| `fs.pol_history` | действует | [Журнал SQL-операции rollback_policy](../../migrations/pg19/011_gate_advisory_pitr_rls.sql) |
| `fs.pol_release_vote` | действует | [Проверка разрешений в arm_retirement](../../migrations/pg19/012_ir_overlays_graph_search.sql) |
| `fs.pol_original_hold` | действует | [Удержание оригинала через keep_source](../../migrations/pg19/003_pol.sql) |
| `fs.pol_retirement` | действует | [Проверка квитанции при смене состояния реплики](../../migrations/pg19/003_pol.sql) |
| `fs.pol_finding` | действует | [Регистрация замечаний](../../crates/pg/src/policy/review.rs) |
| `fs.pol_influence` | действует | [Прослеживание влияния исправлений](../../crates/pg/sql/influence.sql) |
| `fs.pol_affected_node` | действует | [Проверка охвата замечания](../../crates/pg/sql/active-review.sql) |
| `fs.pol_quality_change` | действует | [Запись событий качества через quality_event](../../migrations/pg19/003_pol.sql) |
| `fs.pol_extension_registration` | действует | [Формирование регистрации расширения](../../adapters/extensions/registry.py) |
| `fs.pol_tenant_gate` | действует | [Выделение ключа блокировки через ensure_tenant_gate](../../migrations/pg19/011_gate_advisory_pitr_rls.sql) |
| `fs.pol_stratum_certificate` | заготовка | [Изменение стадии дрейфа в apply_drift_stage, без штатного допуска модели](../../migrations/pg19/013_pol_calibration_cert.sql) |
| `fs.pol_derived_artifact` | заготовка | [Запись persist_derived_artifact в тестах расширений](../../crates/pg/src/policy/extensions.rs) |
| `fs.pol_derived_lineage` | заготовка | [Запись зависимостей производного результата в тестах расширений](../../crates/pg/src/policy/extensions.rs) |
| `fs.pol_schema_cache` | заготовка | [DDL и политика изоляции, прикладной потребитель не найден](../../migrations/pg19/014_pol_derived_lineage.sql) |
| `fs.rev_amendment` | действует | [Применение исправления](../../crates/pg/src/policy/review.rs) |
| `fs.rev_review_action` | действует | [Фиксация действия рецензента](../../crates/pg/src/policy/review.rs) |
| `fs.rev_reviewer` | действует | [Права рецензента](../../crates/pg/sql/active-review.sql) |
| `fs.rev_provenance` | действует | [Семейства в eligible_amendment_rows](../../migrations/pg19/011_gate_advisory_pitr_rls.sql) |
| `fs.rev_training_permission` | действует | [Защита снимков с действующим разрешением от очистки](../../migrations/pg19/016_snapshot_lifecycle_gc.sql) |
| `fs.rev_training_revocation` | действует | [Исключение отозванных разрешений из допуска](../../migrations/pg19/011_gate_advisory_pitr_rls.sql) |

## Хост и поиск

| Объект | Статус | Потребитель или область проверки |
|---|---|---|
| `fs.hst_external_document` | действует | [Привязка документа в receive_bound](../../migrations/pg19/011_gate_advisory_pitr_rls.sql) |
| `fs.hst_external_version` | действует | [Связь версии с квитанцией в host_refs](../../migrations/pg19/004_hst.sql) |
| `fs.srch_generation` | действует | [Публикация поколения](../../crates/pg/src/search/publication.rs) |
| `fs.srch_entry` | действует | [Построение поисковой проекции](../../crates/pg/src/search/projection.rs) |
| `fs.srch_entry_stage` | заготовка | [Управление секциями attach_search_stage и drop_search_stage, без записи штатным индексатором](../../migrations/pg19/005_srch.sql) |
| `fs.srch_part_chunk` | действует | [Фрагменты частей](../../crates/pg/src/search/projection.rs) |
| `fs.srch_observation_number` | действует | [Числовые наблюдения](../../crates/pg/src/search/projection.rs) |
| `fs.srch_index_member` | действует | [Состав поколения](../../crates/pg/src/search/publication.rs) |
| `fs.srch_cursor` | действует | [Продолжение выдачи](../../crates/pg/src/search/index.rs) |
| `fs.srch_scan` | действует | [Состояние обхода](../../crates/pg/src/search/scan.rs) |
| `fs.srch_scan_item` | действует | [Позиции обхода](../../crates/pg/src/search/scan.rs) |
| `fs.srch_contribution` | действует | [Вклады в результат обхода](../../crates/pg/src/search/scan.rs) |
| `fs.srch_entry_tech_ext` | действует | [Проекция технических токенов](../../crates/pg/src/search/projection.rs) |
| `fs.srch_number_si_ext` | действует | [Индекс диапазонов в СИ](../../crates/pg/src/search/projection.rs) |

## Установщик и пример получателя

Таблицы `sink` живут в отдельной БД примера получателя. В базу ядра они не устанавливаются.

| Объект | Статус | Потребитель или область проверки |
|---|---|---|
| `install.history` | действует | [Сверка истории установки](../../migrations/install/validate.sql) |
| `sink.inbox` | действует | [Идемпотентность приёма в apply](../../migrations/consumer/inbox.sql) |
| `sink.effect` | действует | [Монотонность отзыва эффекта](../../migrations/consumer/inbox.sql) |
| `sink.feedback` | действует | [Привязка замечаний к доставке](../../migrations/consumer/inbox.sql) |
| `sink.revised` | действует | [Применение пересмотра](../../migrations/consumer/revise.sql) |

## Пакеты Cargo

| Объект | Статус | Потребитель или область проверки |
|---|---|---|
| `unidock-cli` | действует | [Сборка и испытания службы](../../.github/workflows/ci-rust.yml) |
| `unidock-reader-worker` | действует | [Сборка и испытания изолированного ридера](../../.github/workflows/ci-rust.yml) |
| `unidock-pdf-render-worker` | действует | [Сборка и испытания рендерера, профиль PDF выключен по умолчанию](../../.github/workflows/ci-rust.yml) |
| `unidock-core` | действует | [Логика допуска и сборки в службе](../../bins/unidock/Cargo.toml) |
| `unidock-model` | действует | [Контракты службы](../../bins/unidock/Cargo.toml) |
| `unidock-pg` | действует | [Слой хранения службы](../../bins/unidock/Cargo.toml) |
| `unidock-io` | действует | [Обмен службы с хостом и ридером](../../bins/unidock/Cargo.toml) |
| `unidock-process` | действует | [Управление дочерними процессами в слое ввода-вывода](../../crates/io/Cargo.toml) |
| `unidock-reader-api` | действует | [Контракт изолированного ридера](../../bins/reader-worker/Cargo.toml) |
| `unidock-readers` | действует | [Реестр форматов ридера](../../bins/reader-worker/Cargo.toml) |
| `unidock-doc-geom` | заготовка | [Испытания преобразований геометрии, отдельный инструмент doc-geom](../../.github/workflows/ci-rust.yml) |
| `unidock-verifier-core` | заготовка | [Испытания математической верификации](../../.github/workflows/ci-rust.yml) |
| `unidock-client` | действует | [Запуск отдельного графического клиента](../../ops/studio.sh) |

Статус пакета не распространяется автоматически на все его модули. Например, [extension_runner](../../crates/io/src/extension_runner.rs) в составе `unidock-io` проверяется модульным тестом. Штатный вызов из службы не найден. Запись производных артефактов проверяется в [тесте расширений](../../bins/unidock/tests/domain_extensions.rs).
