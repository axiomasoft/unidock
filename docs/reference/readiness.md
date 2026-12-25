# Сводка готовности и ограничений (пред-альфа)

[Документация](../README.md) · [Архитектура](../architecture/overview.md) · [Подключение хоста](../integration/host-integration.md) · [Телеметрия](../integration/telemetry.md)

> **Стадия:** ранняя **пред-альфа**. Выпуск `1.0` или публичная альфа **не объявлены**. Открытые блокеры ведутся в [backlog/](../../backlog/README.md).

## Матрица проверенных профилей

| Профиль | Статус | Подтверждено | Блокирующие условия для перевода в боевой режим |
|---|---|---|---|
| `cpu-only` | Пред-альфа (базовый локальный контур) | Чистая Docker-сборка, обновление, `DR-чеклист`, `G13`, `zstd1`, русский/триграммный/числовой поиск, `PackageQuota`, `cgroup v2`, `reap()`, `observability/1`, `EXP-1`, `E06`, `E14`, `verify_host_sdk` | Независимая приёмка `D15` (60 семейств, живой gold с `Krippendorff α ≥ 0.800`) и `E05` (сканы/смешанные PDF) |
| `cpu-hybrid-agent` | Экспериментальный (выключен по умолчанию) | Профиль Compose, контракты `HybridCascadeExecutor`, прямые CLI-адаптеры AGY/Codex, SSRF-safe HTTP и `USD-8` сверка | Явный opt-in, подтверждённые квоты/ZDR хоста, независимая приёмка `E08` / `E13` и `D15` |
| `gpu-hybrid` | Каркас (не аттестован на целевом GPU) | Конфигурация профиля и контракты `EvidenceBundle` / `VisionCanary` | Натурный прогон на целевом GPU-узле, измерение задержек и `D15` |

## Проверенные боевые пределы и механизмы

- **Квоты (`D17`, `PackageQuota`):** раздельная политика `PackageQuota::training()` и `PackageQuota::production()`, дисковая SST-арена `E01` (>16 МиБ без удержания всех строк в RAM; интеграция в поток XLSX внутри `reader-worker` запланирована), структурное сканирование PDF на 500 страниц.
- **Изоляция процессов:** `CgroupGuard` (`cgroup v2` с `cgroup.kill` и fallback на `killpg`) для дочерних воркеров и конвертеров.
- **Очередь и наблюдаемость (`E12`):** периодический `reap_expired()` (освобождает только просроченные аренды без отправки далее `not_sent` согласно `D07`), приоритетный `LoadShedder` (`P0`–`P3`), метрики `observability/1` (`/unidock metrics`: `expired_leases`, `unlinked_open_fds`, `originals_du_bytes`, `df_minus_du_bytes`, `n_dead_tup`, `max_backend_xmin_age`, goodput/attempts, consumer lag).
- **Хранение, права и DR (`E06`, `E14`, `EXP-1`):** конкурентное удержание/освобождение (`release_vote`, `retirement`, `original_hold`), `EXP-1` (16 потоков `put` + 100k событий), fail-closed при недоступности PDP (`E06`), опциональное per-object DEK crypto-shredding (Encrypt-then-MAC на базе HMAC-SHA256 + SHA-256 CTR с затиранием/fsync/unlink DEK), `DR-чеклист` (`checksum_failures == 0`, `amcheck`/`bt_index_check`, `verify-store`, `ready`, `metrics`).
- **Репетиция `G13`:** разнесённые контейнеры, потеря inbox после ACK, восстановление пропуска в истории, отказ на чужом/устаревшем курсоре и немедленный `SourceDeniedError` при отзыве прав между страницами.
- **Supply-chain, 152-ФЗ и статгейты:** `deny.toml`, `lockfile.toml` (разделение лицензий кода и данных с локализацией `RU`), офлайн-скан RustSec в `tools/security/audit.py`, property-тесты в `crates/core/src/proptest_suite.rs`, snapshot-тесты в `crates/core/tests/snapshots.rs`, 4-сторонний аудит таблиц с чистым Python BLAKE3 и mutation-тестом валидатора (`1.0`), чистые статгейты `D15` (`Krippendorff α`, `cluster bootstrap`, `Clopper-Pearson`, `Needleman-Wunsch aligned F1`) и телеметрия `host-telemetry/1`.

## Закрытые по умолчанию возможности и открытые блокеры

1. **Штатный PDF/OCR закрыт по умолчанию** до независимой выборки `D15` и приёмки `E05` ([backlog/d15-independent-acceptance](../../backlog/d15-independent-acceptance/README.md)).
2. **Внешние агенты и коммерческие API выключены по умолчанию** (`opt-in`, `max_retries=0`, явная проверка ZDR и квот; [backlog/gpu-hybrid-qualification](../../backlog/gpu-hybrid-qualification/README.md)).
3. **Физическое удаление оригиналов выключено по умолчанию** до операционного подписания `E14` / `D13` ([backlog/e14-physical-deletion-signoff](../../backlog/e14-physical-deletion-signoff/README.md)).
4. **Независимая приёмка `D15` не выполнена:** статгейты в `tools/eval/stats.py` проверены на синтетической 60-семейной структуре; для приёмки требуется закрытый корпус с двойной слепой разметкой людей и подтверждённым `Krippendorff α ≥ 0.800` (нижняя граница 95% ДИ).
5. **Ограничения окружения разработки:** бинарники `cargo-audit`, `cargo-deny`, `tesseract` и `scipy` могут отсутствовать на хосте; в репозитории предусмотрен офлайн-аудит `tools/security/audit.py` и чисто стандартные реализации статгейтов и BLAKE3.
6. **Переключение конкретного внешнего хост-приложения** выполняется в его собственном репозитории после независимого `G13` и соблюдения пошагового перехода из [host-integration.md](../integration/host-integration.md).
