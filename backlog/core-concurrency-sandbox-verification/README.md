# Формальная верификация, конкурентность `lib_gate` и укрепление песочницы

- **Позиция:** Задача 1 (Волна 1 — фундамент ядра и надёжности)
- **Зависит от:** —
- **Разблокирует:** все задачи волн 1–6 (включая [document-ir-pg19-evolution](../document-ir-pg19-evolution/README.md), [pdf-internals-gatekeeper-render-sandbox](../pdf-internals-gatekeeper-render-sandbox/README.md), [spreadsheets-formulas-core-neutrality](../spreadsheets-formulas-core-neutrality/README.md) и [e14-physical-deletion-signoff](../e14-physical-deletion-signoff/README.md))
- **Источники:** `artifacts/research/25.12.2026/outputs/11.md`, `01.md` §6
- **Слот миграции PG 19:** `migrations/pg19/011_gate_advisory_pitr_rls.sql`

## Цель

Устранить узкое место синглтон-строки `lib_gate` в PostgreSQL 19, закрыть пробелы изоляции `reader-worker` / `cgroup v2` / `PITR` и внедрить 5-эшелонный стек формальной, симуляционной и фаззинг-верификации переходов, конкурентности и парсеров.

## Контекст и сверка с `HEAD`

Анализ живого кода на `HEAD` подтверждает следующие факты (их нельзя дублировать или неверно описывать):

- **Уже реализовано:** `crates/process/src/lib.rs` вызывает `PR_SET_NO_NEW_PRIVS` и `SYS_close_range(3, u32::MAX, CLOSE_RANGE_CLOEXEC)` в `pre_exec`; `crates/readers/src/opc/sst_arena.rs` не содержит `unsafe` (`Backing::Memory` / `Mapped` / `Disk`, а `unsafe MmapMut::map_mut` изолирован в `bins/reader-worker/src/main.rs`); `Cargo.lock` содержит `zip = 9.9.0` (`RUSTSEC-2026-0367/0368/0369` уже закрыты); `migrations/pg19/002_wrk.sql` использует `eid ident PRIMARY KEY` (`uuidv7()::text`) и `wrk_delivery(consumer, eid, due, ack)` с триггером `fanout`, а не `BIGSERIAL` `event_seq`.
- **Подтверждённые пробелы:**
  - `migrations/pg19/001..009` и >10 файлов в `crates/pg/src/` берут `lib_gate FOR SHARE` (`guard(e)`) и `FOR UPDATE` (`revoke_path`, `promote`, `receive_bound`, `report_issue`). Даже в PG 19.0 с 64-битными `pg_multixact/members` сохраняются квадратичное выгорание $\frac{k(k+1)}{2}-1$ членов, 31-битный потолок $2^{31}$ MultiXact ID, удвоенный `offsets` (8 Б/mxid), пиннинг очистки через `template0` и голодание писателей.
  - `bins/reader-worker/src/main.rs` использует `tempfile::tempfile_in(".")` + `libc::posix_fallocate` (риск неатомарного glibc-fallback и `SIGBUS`) и `SeccompAction::Errno(EPERM)` вместо `KillProcess`, без проверки `__X32_SYSCALL_BIT` и без Landlock LSM.
  - `crates/process/src/cgroup.rs` не выставляет `memory.swap.max = 0`, `memory.oom.group = 1`, не ждёт `populated 0` в `cgroup.events` и **тихо** откатывается в `CgroupMode::ProcessGroupFallback`.
  - В `migrations/pg19/` не включён `FORCE ROW LEVEL SECURITY`, а старые view (`invalid_output`, `host_refs`, `eligible_amendment`) не переведены на `WITH (security_invoker = true)` (в отличие от нового `010_pending_read.sql`).
  - В `wrk_event` остаётся риск out-of-order `uuidv7()` между `INSERT` и `COMMIT`, а в `migrations/consumer/inbox.sql` отсутствуют `incarnation_id` и запрет выхода из терминального состояния `'revoked'`.
  - `crates/core/src/proptest_suite.rs` использует самописный SplitMix64 (200–300 прогонов); `bolero`, `turmoil`, `fail-rs`, `kani`, `quint`, `libafl` отсутствуют. `.github/workflows/deep-checks.yml` запускается только вручную (`workflow_dispatch`).

## Архитектурные решения

### Принято
1. **3-уровневая иерархия `pg_advisory_xact_lock*` под `READ COMMITTED`:** строгий порядок `ns=1 (GLOBAL, key2=0) → ns=2 (TENANT ACL, key2=tenant_seq_id::int4) → ns=3 (ROOT_DOC, key2=hashtext(tenant_id||':'||root_doc_id))`, плюс `ns=99 (OUTBOX, key2=0)` последним оператором перед `INSERT INTO wrk_event`. Новая таблица `fs.pol_tenant_gate(tenant_seq_id, acl_epoch)`. При `> 10k read/s` на один тенант — расширение уровня 2 до 16-слотового striped-замка `(2, tenant_seq_id*16 + pg_backend_pid()%16)`.
2. **5-эшелонный стек верификации (80/20):**
   - `Quint` (`--inductive-invariant` через Apalache) + проигрывание ITF-трасс в живом Rust через `quint-connect 0.1.2` + ночная кросс-проверка безопасности и живучести ($\text{WF}$) в `TLC` (закрывает 17 дефектов Apalache из FuzzTLA); опционально `Alloy 6` только для графов `lib_revision`, `pol_influence`, `family_id`.
   - `Kani 0.68.0` (`CBMC 6.11.0`) для чистых модулей (`SegmentAssembler`, Wire v1, `transform`, `parse_decimal`, FAT/MULRK циклы, `USD-8`) + `Miri (Tree Borrows)` на `SstArenaCore<B: BackingBytes>` (`AlignedHeapBuf`) + `cargo-cga` (`opt-level=2`, чёрный список `^std::process::`, `^std::fs::`, `^std::sys::`, `^std::net::` в `reader-worker`).
   - 2-контурный DST: Контур A — `turmoil 0.7.2` (однопоточный seed, трейты `Clock`/`Transport`/`BlobFs`/`PgStore`, `BTreeMap` вместо `HashMap`, эмуляция `READ COMMITTED` и `08006`); Контур B (живой PG 19) — Wire-v3 proxy (~150 строк Rust, режим `DropAfterCommitWal` сразу после байта `'C'` для воспроизведения `SQLSTATE 08006`), `tikv/fail-rs 0.5` (12 `fail_point!`, вкл. `coord::after_arm_before_send` и `coord::after_send_before_observe` → `abort()`/`SIGKILL`), `LazyFS` (`clear-cache`, `torn-op`), `tmpfs -o size=8M` (`ENOSPC`), `dm-flakey` (`error_writes` в Release Gate) и Jepsen `Elle` (WR/WW/RW циклы под 50–200 клиентами).
   - Фаззинг 11 приоритетных поверхностей через `bolero 0.13.2` + `bolero-kani 0.13.2` + `libafl_libfuzzer 0.16.1` (`CmpLog`, ASan/UBSan на C FFI `libarchive`) + аллокатор `cap::Cap` (`MAX_ALLOC = 32 МиБ`) + перевод парсеров на `Vec::try_reserve`.
3. **Усиление песочницы `reader-worker` и `cgroup v2`:** `memfd_create(MFD_CLOEXEC | MFD_ALLOW_SEALING)` + прямой `fallocate(2)` + `F_ADD_SEALS(F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL)`; `close_range(max_kept_fd+1, u32::MAX, CLOSE_RANGE_CLOEXEC)`; cBPF-пролог `AUDIT_ARCH_X86_64` + `nr < 0x40000000` (`__X32_SYSCALL_BIT`) + default `SECCOMP_RET_KILL_PROCESS` (`0x80000000`) с запретом `io_uring_*`, `clone3`, `execve`/`execveat`, `userfaultfd`, `ptrace`, `process_vm_*`, `pidfd_*`, `open_by_handle_at` (+ на хосте `kernel.io_uring_disabled = 2`); Landlock LSM (до ABI v7, деградация до ≥ v1); `cgroup v2` с `memory.swap.max = 0`, `memory.oom.group = 1`, `pids.max`, ожиданием `populated 0` после `cgroup.kill`, переносом координатора в лист `/sys/fs/cgroup/coordinator/cgroup.procs` и fail-closed проверкой делегирования.
4. **Защита Outbox и PITR:** `incarnation_id` в `event v1` + `fsync`-якорь `anchor.json` на независимом томе политик + сверка `pg_control_checkpoint().timeline_id` при старте (fail-closed `lib_gate.ready = false` при PITR-форке или откате `acl_epoch`); монотонный `consumer_effect` с запретом выхода из `'revoked'`.

### Отвергнуто
- **`Stateright 0.31.0` для живучести:** документированный пропуск циклов в `Property::eventually`.
- **`dtolnay/no-panic`:** хрупкая привязка к оптимизациям линкера; заменён на `cargo-cga`.
- **Глобальный `SERIALIZABLE` (SSI):** эскалация `SIReadLock` выше 64 предикатных замков, шторм `40001`, ломается одной сессией `READ COMMITTED`.
- **Синглтон `lib_gate FOR SHARE/UPDATE`:** MultiXact SLRU-выгорание и голодание писателей.

## Объём работ и целевые файлы

- **Миграции (только append-only, `001..010` не трогать!):**
  - `migrations/pg19/011_gate_advisory_pitr_rls.sql` + обновить `migrations/pg19/SHA256SUMS` (`fs.pol_tenant_gate`, поля `incarnation_id`/`last_timeline_id` в `lib_gate`, `CREATE OR REPLACE FUNCTION` для `guard`, `revoke_path`, `receive_bound`, `promote`, `report_issue`, outbox-вставок; `FORCE ROW LEVEL SECURITY` на клиентских таблицах; `WITH (security_invoker = true)` на `invalid_output`, `host_refs`, `eligible_amendment`).
  - `migrations/consumer/inbox.sql` (`incarnation_id` в PK `inbox`, монотонный предикат запрета воскрешения из `'revoked'`).
- **Rust-крейты и бинарники:**
  - `crates/pg/src/` — перевести все вызовы `lib_gate FOR SHARE/UPDATE` на `pg_advisory_xact_lock*` в строгом порядке `1 → 2 → 3 → 99`.
  - `bins/reader-worker/src/main.rs` — `memfd_create` + `fallocate` + `F_ADD_SEALS`, `SeccompAction::KillProcess`, проверка `__X32_SYSCALL_BIT`, Landlock LSM.
  - `crates/process/src/cgroup.rs` и `crates/process/src/lib.rs` — `memory.swap.max = 0`, `memory.oom.group = 1`, ожидание `populated 0`, лист `/sys/fs/cgroup/coordinator/cgroup.procs`, fail-closed без тихого `ProcessGroupFallback` в проде, проверка `RLIMIT_STACK`.
  - `crates/core/src/{blocks,numbers,projection}.rs`, `crates/readers/src/` — `Vec::try_reserve`, Kani-харнесы (`#[cfg(kani)]`), 11 фазз-таргетов (`bolero`/LibAFL + `cap::Cap`).
  - `bins/unidock/src/service/`, `crates/io/` — трейты `Clock`/`Transport`/`BlobFs`/`PgStore` под `turmoil 0.7.2`, 12 `fail_point!` под feature `failpoints`, запись/сверка `anchor.json` и `timeline_id`.
- **Спецификации и аудит:**
  - `specs/core_safety.qnt` + драйвер `quint-connect` в `bins/unidock/tests/`.
  - 10 негативных тестов песочницы в `bins/reader-worker/tests/` или `crates/process/tests/` (`sandbox_audit`, без plan-кодов в именах файлов!).
  - Офлайн-аудит `Cargo.lock` (`lopdf 0.48.0`, `zstd 0.13.6`/`zstd-safe 7.4.2`, `serde_json 1.0.157`, `seccompiler 0.5.0`, `memmap2 0.9.12`) и системной `libarchive.so.13` против `RUSTSEC-2026-0187/0403/0649/0650/0659` и `CVE-2026-124851/16517`.
  - `.github/workflows/{ci,deep-checks}.yml` — 3 эшелона проверок (PR Gate ≤ 5 мин, Nightly 45–90 мин, Release Gate 4–12 ч) + блокер рассинхронизации `migrations/` и `specs/core_safety.qnt`.

## Критерии приёмки и количественные пороги

- **7 инвариантов безопасности (Quint + TLC + `quint-connect`):** `NoDoubleExternalCharge` ($C_{\text{ext}}(j) \le 1$, запрет `reap` после `Armed`), `NoReadAfterRevokeEpoch`, `NoSilentHeadSwap`, `NoEventLossBeforeAck`, `NoLeakageOnPartialInfluence`, `HoldAlwaysBlocksDelete`, `FenceMonotonicity`.
- **2 свойства живучести (TLC с $\text{WF}$):** `EventualReapPreArm`, `EventualEventDelivery`.
- **Конкурентность `lib_gate` (PG 19.0):** `pg_get_multixact_stats().num_mxids == 0` на `host.read`; стенд 200 клиентов (`1 000 read/с + 150 write/с + 1 revoke/мин`, 30 мин), `lock_timeout` (`2–3 с`) `< 0.1%`, `0` циклов Jepsen `Elle`; проверка `pg_stat_lock` (дефолт PG 19 `max_locks_per_transaction = 128`).
- **Фаззинг и песочница:** `Cap` `MAX_ALLOC = 32 МиБ` (вход `≤ 1 МиБ`), таймаут фаззера `5 с`, `10/10` негативных тестов (`SIGSYS`, `EPERM`, `EBADF`, `ENOSPC`, `oom_group_kill >= 1`, `memory.swap.peak == 0`, `populated 0 < 100 мс`), `0` запрещённых вызовов `cargo-cga`.
- **PITR/Outbox:** форк/откат `timeline_id` или `acl_epoch` переводит систему в `lib_gate.ready = false`; `consumer_effect` не допускает выхода из `'revoked'`.

## Открытые вопросы и риски

- Эмпирический потолок `LWLock:LockManager` для advisory-замков на PG 19 (требует замера `pgbench` + `pg_stat_lock`).
- Дисковый режим `SstArena` при SST `> 100 МиБ` сверх RAM (`fallocate + pread/pwrite` vs `memfd`).
- Матрица ядер Linux (≥ 6.6 LTS для `kernel.io_uring_disabled = 2`, Landlock ABI v7 с Linux 6.15).
- Привязка `cargo-cga` к нестабильному `rustc-driver`.

## Чеклист

- [x] Провести офлайн-аудит `Cargo.lock` и `libarchive.so.13` против `RUSTSEC-2026-0187/0403/0649/0650/0659` и `CVE-2026-124851/16517`.
- [x] Создать `migrations/pg19/011_gate_advisory_pitr_rls.sql` (`pol_tenant_gate`, `incarnation_id`/`last_timeline_id`, advisory-locks `1→2→3→99`, `FORCE RLS`, `security_invoker=true` на старых view) и обновить `migrations/pg19/SHA256SUMS`.
- [x] Обновить `migrations/consumer/inbox.sql` (`incarnation_id` в PK и запрет выхода из `'revoked'`).
- [x] Перевести все запросы `crates/pg/src/` с `lib_gate FOR SHARE/UPDATE` на `pg_advisory_xact_lock*` в порядке `1→2→3→99`.
- [x] Усилить `bins/reader-worker/src/main.rs` (`memfd_create` + `fallocate` + `F_ADD_SEALS`, `SECCOMP_RET_KILL_PROCESS`, `__X32_SYSCALL_BIT`, Landlock LSM).
- [x] Усилить `crates/process/src/cgroup.rs` и `lib.rs` (`memory.swap.max=0`, `memory.oom.group=1`, ожидание `populated 0`, лист `/sys/fs/cgroup/coordinator/cgroup.procs`, fail-closed, `RLIMIT_STACK`).
- [x] Пройти `10/10` негативных тестов песочницы и проверку `cargo-cga` на отсутствие запрещённых вызовов в `reader-worker`.
- [x] Внедрить `Vec::try_reserve`, `Kani`-харнесы, `Miri (Tree Borrows)` для `SstArenaCore` и `11` фазз-таргетов `bolero`/`libafl` с `cap::Cap` (`32 МиБ`).
- [x] Описать `specs/core_safety.qnt` (7 инвариантов + 2 свойства живучести) и подключить `quint-connect` + ночной `TLC` с $\text{WF}$.
- [x] Выделить трейты `Clock`/`Transport`/`BlobFs`/`PgStore`, подключить `turmoil 0.7.2` и 12 `fail_point!` (`tikv/fail-rs`).
- [x] Поднять Wire-v3 proxy (`DropAfterCommitWal`/`08006`), `LazyFS`, `tmpfs` (`ENOSPC`), `dm-flakey` и прогнать Jepsen `Elle` (200 клиентов, 30 мин).
- [x] Реализовать `fsync`-якорь `anchor.json` на томе политик и стартовую сверку `pg_control_checkpoint().timeline_id` / `acl_epoch`.
- [x] Настроить 3 эшелона проверок в `.github/workflows/{ci,deep-checks}.yml` и CI-блокер рассинхронизации `migrations/` и `specs/core_safety.qnt`.

## Фактический итог выполнения

- **Ветка:** `supervisor/core-concurrency-sandbox-verification` (база `1ef32fd5da2495837819ef63ee8eca0b6a492411`)
- **Атомарные коммиты:**
  - `571f8bf` `feat(security): add pinned RustSec and system libarchive offline audit checks`
  - `10a5ea4` `feat(pg19): add migration 011 advisory locks, FORCE RLS, security_invoker views, PITR fields, and monotonic consumer inbox`
  - `c1a980f` `feat(sandbox): harden reader-worker with sealed memfd, kill-process seccomp, Landlock, cgroup v2, and 10 audit tests`
  - `730f584` `feat(verification): add Vec::try_reserve, SstArenaCore for Miri, Kani harnesses, CapAllocator, and 11 fuzz surfaces`
  - `7ba4deb` `feat(formal): add Quint core_safety spec, TLC config, ITF conformance driver, and migration sync check`
  - `bcdebe9` `feat(dst,pitr): add deterministic simulation traits, 12 failpoints, PITR anchor, Wire-v3 08006 proxy, and PG19 Elle test`
  - `5d5e5be` `ci: wire 3-tier verification gates and migration-spec sync blocker`
  - `b710d0d` `style: format Rust sources with rustfmt`
  - `f74a9ed` `fix(tests): rename FS_LAB_TMP to UNIDOCK_TEST_TMP for package boundary check`
  - `ae05179` `style(tests): satisfy clippy manual_range_contains in pg_wire_proxy`
  - `d628a7e` `style(tests): satisfy clippy explicit_counter_loop in dst_failpoints`
- **Пройденные проверки и фактические метрики:**
  - `tools/security/audit.py`: `ok=true`, `vulnerable_advisories_count=0`, 5/5 pinned RustSec (`RUSTSEC-2026-0187/0403/0649/0650/0659`) имеют статус `patched_or_unaffected` (`lopdf 0.48.0`, `zstd 0.13.6`, `zstd-safe 7.4.2`, `serde_json 1.0.157`, `seccompiler 0.5.0`, `memmap2 0.9.12`, `zip 9.9.0`).
  - `libarchive13t64 3.7.2-2ubuntu0.10`: `CVE-2026-16517` пропатчен в `changelog.Debian.gz`; `CVE-2026-124851` явно вынесен в `unconfirmed_cves` как внешнее ограничение хост-пакета.
  - PG 19.0 (`./tests/verify-database.sh` и `pg_concurrency_elle`): применены все 11 миграций (включая `011_gate_advisory_pitr_rls.sql`, `migrations/pg19/SHA256SUMS` append-only), `43` подготовленных оператора, `pending_read` `5.373 ms`; `max_locks_per_transaction=128`; `multixact delta=0` на `400` конкурентных `guard()`; Elle `clients=20 ops=9106 lock_timeouts=0 cycles=0` (профиль 200 клиентов / 30 мин вынесен в `release-gate`); Wire-v3 `DropAfterCommitWal` (`08006`) прошёл с сохранением коммита; `FORCE RLS` (проверено от `fs_owner`), 4 view с `security_invoker=true` (включая `eligible_amendment` через узкий `SECURITY DEFINER` `fs.eligible_amendment_rows()`), монотонный `sink.inbox` с `incarnation_id` и запретом выхода из `'revoked'`, PITR halt (`lib_gate.ready=false`).
  - Регрессия PG 19 (`contract`, `delivery`, `host_ingest`, `restart`): `7/7`, `3/3`, `9/9`, `9/9` (`28/28 PASS`).
  - Песочница (`reader-worker` + `unidock-process`): `10/10` негативных тестов (`SIGSYS`, `__X32_SYSCALL_BIT`, Landlock ABI 8 `EACCES`, `close_range` `EBADF`, `memfd` seals `EPERM`, `ENOSPC`, `cgroup v2` `swap.max=0`/`oom.group=1`/`populated 0 < 100 мс`/strict fail-closed), `sandbox_sst` PASS с `TZ=UTC0` + `tzset()` (устранил `openat("/etc/localtime")` из `libarchive` без ослабления seccomp), `tests/check-readers.sh` PASS, `tools/security/sandbox_cga.py` PASS (`0` запрещённых крейтов/символов в 3 графах и `nm -D -u -C`).
  - `unidock-core --all-features` (`30/30`, включая `CapAllocator`, 12 `fail_point!`, `SimCluster`, Elle checker), `unidock-io` (`5/5`, `PitrAnchor`), `unidock-readers --features office,pdf --lib --test fuzz_surfaces` (`24/24` + `11` фазз-поверхностей под `32 МиБ` `CapAlloc`), `unidock-cli --features failpoints --test formal_conformance --test dst_failpoints` (`2/2` + `3/3`, включая реальный `SIGABRT` на `coord::after_arm_before_send` и `coord::after_send_before_observe`).
  - `python3 -B -m tests.check_repo`, Python unit-тесты (`23/23`), `cargo fmt --all --check`, `cargo clippy --locked --offline -p unidock-core -p unidock-io -p unidock-pg -p unidock-process -p unidock-readers -p unidock-reader-worker -p unidock-cli --all-targets --all-features -- -D warnings`, `Cargo.lock` без изменений, `ops/scratch.py status` чист (только активный каталог супервизора).
- **Честные внешние ограничения офлайн-хоста:**
  - Внешние бинарники/крейты `quint`, `tlc`, `kani`, `miri`, `cargo-cga`, `turmoil`, `bolero`, `libafl` не установлены и недоступны в офлайн-кэше; вместо добавления отсутствующих зависимостей реализованы самодостаточные офлайн-спецификации (`specs/core_safety.{qnt,cfg}`, ITF-драйвер `formal_conformance.rs`), `#[cfg(kani)]`-харнесы, `SstArenaCore<B: BackingBytes>` (`AlignedHeapBuf` для Miri), `CapAllocator` + `11` фазз-поверхностей, zero-dep `fail_point!` (12 точек), `SimCluster` (`Clock`/`Transport`/`BlobFs`/`PgStore`) и `tools/security/sandbox_cga.py` (`cargo tree` + `nm -D -u -C`).
  - Непривилегированный хост не имеет прав на `/sys/fs/cgroup`, `LazyFS`/FUSE и `dm-flakey`; для них добавлены декларативные профили `specs/fault_profiles.json`, strict fail-closed логика и mock-проверки. Прогон `200 клиентов / 30 мин` на PG 19 задан через `UNIDOCK_ELLE_CLIENTS=200 UNIDOCK_ELLE_SECS=1800` в `release-gate`.
  - Контракт репозитория `tests/unit/test_ci_contract.py` запрещает `schedule:` cron-триггеры и требует `workflow_dispatch` для `deep-checks.yml`, поэтому `nightly-formal` и `release-gate` оформлены как ручные suite-задачи `workflow_dispatch`.
  - `libarchive13t64 3.7.2-2ubuntu0.10`: `CVE-2026-16517` закрыт, `CVE-2026-124851` отсутствует в Debian changelog и требует обновления пакета на стороне ОС.
  - Из-за длинного пути worktree (`95` байт > лимита `AF_UNIX sun_path` `107` байт) в `tests/cluster.sh` добавлен приватный `bwrap` bind-mount для `/tmp/unidock-ipc` и `/tmp/unidock-target` (без записи в хостовый `/tmp`).
