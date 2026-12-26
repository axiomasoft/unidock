# Операционное подписание физического удаления (`D13` / `E14`)

- **Позиция:** Задача 16 (Волна 6 — финальная аттестация и приёмка)
- **Зависит от:** `core-concurrency-sandbox-verification` (завершена, архив в Git), `document-ir-pg19-evolution` (завершена, архив в Git)
- **Разблокирует:** отключение режима `keep` по умолчанию (при положительном решении владельца)
- **Источники:** `artifacts/research/25.12.2026/outputs/11.md`, `01.md`

## Цель

Подтвердить и подписать эксплуатационную процедуру физического удаления оригиналов (`release_vote`, `retirement`, `original_hold`) и опционального `crypto-shredding` (удаление ПДн без переписывания WORM-бэкапов) перед отключением режима `keep` по умолчанию.

## Контекст

Механизмы конкурентного удержания/освобождения, fail-closed при недоступности PDP (`E06`), `EXP-1`, per-object DEK `crypto-shredding` и DR-чеклист реализованы и проверены автотестами (`bins/unidock/tests/retention_dr.rs`, `ops/dr_check.py`). По `D13` физическое удаление остаётся отключённым до операционного подписания и закрытия дополнительных проверок PITR/инвариантов из задач Волны 1.

## Критерии приёмки

- Подтверждён порядок взаимодействия с внешним хостом при отзыве, споре и истечении всех удержаний.
- Проверена репетиция восстановления из холодного бэкапа (`ops/volumes.py restore`) с верификацией, что удалённые по `crypto-shredding` объекты не восстанавливаются, а удерживаемые читаются без потерь — в том числе для вынесенных растров `lib_ir_raster_ref` ↔ том `originals`/`lib_blob`.
- Проверена защита от PITR-форка и отката `acl_epoch` (`anchor.json` + `pg_control_checkpoint().timeline_id` + `incarnation_id` в `inbox.sql`), а также сбои диска `LazyFS`/`dm-flakey`.
- Формально доказан инвариант `HoldAlwaysBlocksDelete` в `specs/core_safety.qnt` (`Quint` + `TLC`).
- Утверждена процедура ручного расследования несовпадений журнала и `checksum_failures`.

## Чеклист

- [x] Провести полную репетицию `E14` на отдельном стенде с имитацией нескольких владельцев удержаний и конкурентного освобождения.
- [x] Проверить цикл `crypto-shredding` (затирание/fsync/unlink DEK) и последующее восстановление из резервной копии.
- [x] Пройти DR-чеклист (`ops/dr_check.py`, `pg_amcheck`, `verify-store`, `ready`, `metrics`) на копии целевого размера.
- [ ] Проверить PITR-якорь `anchor.json`, `pg_control_checkpoint().timeline_id`, `incarnation_id` в `inbox.sql` и прогон `LazyFS`/`dm-flakey` из `core-concurrency-sandbox-verification` (завершена, архив в Git). _(Частично: `anchor.json` fail-closed при отсутствии файла, `timeline_id`, `incarnation_id`, `dst_failpoints` и `pg_concurrency_elle` пройдены; `lazyfs` не установлен, `dmsetup`/`dm-flakey` требует root — отчёт `target/reports/t16-technical-verification.md`.)_
- [x] Проверить согласованность DEK `crypto-shredding`, GC и холодного бэкапа между `lib_ir_raster_ref` и томом `originals`/`lib_blob` из `document-ir-pg19-evolution` (завершена, архив в Git). _(`UNIDOCK_BLOB_DIR=/originals/lib_blob` закреплён в `deploy/compose.yaml`, пройден `e14_raster_ref_dek_crypto_shredding_and_cold_backup` и живой `verify_retention_dr.py`.)_
- [ ] Подтвердить формальный инвариант `HoldAlwaysBlocksDelete` в `specs/core_safety.qnt` (`Quint` + `TLC`). _(Частично: `check_spec_sync`, `test_spec_sync` и `formal_conformance` 2/2 пройдены; `quint` и `tlc` на хосте не установлены.)_
- [ ] Оформить операционное подписание и обновить ограничения в `docs/reference/readiness.md` и `docs/integration/host-integration.md` (`D13`).

## Результаты технической репетиции (готово к операционному sign-off)

- **Дефолт `keep` (`D13`) не отключён.** Все технические проверки выполнены на изолированных стендах; отключение `keep` ожидает явного операционного подписания владельца. Подробный отчёт с фактическими командами: `target/reports/t16-technical-verification.md`.
- **Исправлены дефекты при проверке T16:** `bins/unidock/src/service/state.rs` (удаление `/journal/anchor.json` теперь вызывает `halt_gate_on_pitr(db, "anchor_missing")` и возвращает `Error::Journal`), `deploy/compose.yaml` (`UNIDOCK_BLOB_DIR=${UNIDOCK_BLOB_DIR:-/originals/lib_blob}`).
- **Rust E14 + `EXP-1` + `E06` + `crypto-shredding`** (`bins/unidock/tests/retention_dr/` через `tests/cluster.sh`, 6/6 `ok`):
  - несколько владельцев удержаний (`owner_legal`, `owner_audit`), отказ на чужое снятие, блокировка при частичном освобождении и сериализация гонки `keep_source` ↔ `arm_retirement` (`hold_won=true, arm_won=false`);
  - `e14_crypto_shredding_worm_backup_restore`: затирание нулями / `fsync` / `unlink` `.dek` + `.shredded`-надгробие, восстановление конвертов из холодного WORM-бэкапа (`obj_held` читается без потерь, `obj_shredded` возвращает `Error::Denied`, повторное шифрование под тем же `object_id` запрещено);
  - `e14_raster_ref_dek_crypto_shredding_and_cold_backup`: 2 вынесенных `png1`-растра (`lib_ir_raster_ref` + `lib_blob`), `DekKeyStore` + холодный бэкап, уничтожение DEK и `lib_blob.blocked=true` на втором растре → первый читается в обоих слоях, второй получает `Error::Denied` в обоих слоях;
  - `exp1_16_concurrent_puts_and_100k_events_revocation` (`path_ok=1ms`), `e06_fail_closed_when_pdp_down`.
- **Живой Docker Compose E14/DR** (`tests/verify/verify_retention_dr.py`, отчёт `target/reports/retention-dr.json`):
  - `policy` остановлен → `read` и `status` закрываются (`E06` fail-closed), после перезапуска чтение восстанавливается;
  - дефолт `keep` блокирует `arm_retirement`, `original_hold` отзывает `pol_release_vote`, чужой владелец получает отказ, частичное снятие блокирует удаление, повторный `arm_retirement` идемпотентен (`false`), после физического `unlink` и `finish_retirement` реплика переходит в `removed`;
  - холодный бэкап и восстановление (`ops/volumes.py save/restore`) на чистый проект: `/store/anchor.json` присутствует на обоих проектах, удаление `/store/anchor.json` на одноразовом `clone` переводит `/unidock ready` в fail-closed (`journal`), удалённый объект остаётся `removed` и отсутствует на диске (`absent`), удерживаемый читается без потерь (`cache.lexeme == "600"`);
  - `ops/dr_check.py`: `ok=true`, `data_checksums=on`, `checksum_failures=0`, `amcheck_ok=true`, `verify_store_ok=true`, `metrics.schema="observability/1"`, `unlinked_open_fds=0`.
- **Регламент расследования** несовпадений журнала (`Error::Journal`) и `checksum_failures` оформлен в [docs/integration/host-integration.md](../../docs/integration/host-integration.md#регламент-расследования-несовпадений-журнала-и-checksum_failures-d13--e14).

## Форма операционного подписания (`D13`)

| Поле | Значение |
|---|---|
| Переключатель в конфиге | `FS_TOOL_PHYSICAL_DELETION_ENABLED=false` (по умолчанию `keep` включён) |
| Отчёт натурной репетиции | `target/reports/retention-dr.json` (`tests/verify/verify_retention_dr.py`) |
| Решение владельца | `______________________` (`оставить keep` / `разрешить удаление по голосу`) |
| Дата и подпись | `____-__-__` · `______________________` |
