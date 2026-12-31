use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use sqlx::{PgConnection, query_scalar};
use std::{
    env,
    fs::{self, File},
    os::{
        fd::AsRawFd,
        unix::{
            fs::{FileTypeExt, MetadataExt, PermissionsExt},
            net::UnixListener,
        },
    },
    path::Path,
    sync::atomic::{AtomicBool, Ordering},
    time::{Duration, Instant},
};
use unidock_cli::Runtime;
use unidock_core::hardening::{Pressure, Priority, SharedShedder};
use unidock_core::{OriginalStore, PolicyGate};
use unidock_io::{Files, Worker, host, policy_client::Policy, record};
use unidock_model::*;
use unidock_pg::{self as pg, Cut, Ingress, installation as install};
mod batch;
mod gc;
pub mod library;
mod peer;
mod pressure;
mod queue_guard;
mod revocation;
mod settings;
mod state;
use peer::ServicePaths;
use settings::Settings;
use state::*;

const SOCKET_BACKLOG: libc::c_int = 64;
const ORPHAN_RECONCILE_INTERVAL: Duration = Duration::from_secs(5);
const MAX_TICK_REQUESTS: usize = 32;

static STOP: AtomicBool = AtomicBool::new(false);
extern "C" fn shutdown(_: libc::c_int) {
    STOP.store(true, Ordering::Relaxed);
}
fn stopping() -> bool {
    STOP.load(Ordering::Relaxed)
}
fn listen(path: impl AsRef<Path>) -> Result<UnixListener> {
    let path = path.as_ref();
    if let Ok(meta) = fs::symlink_metadata(path) {
        ensure!(
            meta.file_type().is_socket() && meta.uid() == unsafe { libc::getuid() },
            "unsafe socket"
        );
        fs::remove_file(path)?;
    }
    let listener = UnixListener::bind(path)?;
    ensure!(
        unsafe { libc::listen(listener.as_raw_fd(), SOCKET_BACKLOG) } == 0,
        "backlog"
    );
    fs::set_permissions(path, fs::Permissions::from_mode(0o660))?;
    listener.set_nonblocking(true)?;
    Ok(listener)
}
fn live(dir: impl AsRef<Path>, path: impl AsRef<Path>) -> Result<()> {
    let file = File::open(dir.as_ref())?;
    ensure!(
        matches!(file.try_lock(), Err(fs::TryLockError::WouldBlock))
            && fs::symlink_metadata(path.as_ref())?.file_type().is_socket(),
        Error::Offline
    );
    Ok(())
}
async fn build(db: &mut PgConnection, rev: &str, settings: &Settings) -> Result<()> {
    let (source, c, r) = pg::binding(db, rev).await?;
    let gate = Policy::remote(&source);
    Runtime {
        db,
        files: &files(),
        worker: &worker()?,
        policy: &gate,
    }
    .build_with_options(&c, &r, false, settings.block_codec, settings.ocr_policy())
    .await?;
    Ok(())
}
async fn reconcile_orphans(db: &mut PgConnection) -> Result<()> {
    // Resolve uncertain G1 under the writer lock. Never unlink a known replica,
    // including lost or disputed copies. Account for space only after unlink.
    let mut tx = sqlx::Connection::begin(db).await?;
    pg::gate::lock_global_exclusive(&mut tx).await?;
    sqlx::query("SELECT epoch FROM lib_gate")
        .execute(&mut *tx)
        .await?;
    let orphans: Vec<String> = query_scalar(
        "SELECT token::text FROM lib_allocation WHERE released_by IS NULL
        AND NOT EXISTS(SELECT FROM lib_replica WHERE object_id=token)",
    )
    .fetch_all(&mut *tx)
    .await?;
    for token in orphans {
        files().discard_staged(&token)?;
        sqlx::query("SELECT release_resource($1,sha256('reconciled'))")
            .bind(token)
            .execute(&mut *tx)
            .await?;
    }
    tx.commit().await?;
    Ok(())
}
async fn tick(
    listener: &UnixListener,
    settings: &Settings,
    shedder: &SharedShedder,
    run_reconcile: bool,
) -> Result<()> {
    let mut db = settings.connection("coordinator").await?;
    let p = pressure::sample_pressure(&mut db)
        .await
        .unwrap_or_else(|_| Pressure::zero());
    // P0 control plane (checks and G1 orphan reconciliation) is never shed.
    shedder.admit(Priority::P0, p)?;
    check(&mut db).await?;
    if run_reconcile {
        reconcile_orphans(&mut db).await?;
    }
    pressure::persist_shedder(Path::new(pressure::SHEDDER_STATE_PATH), &shedder.snapshot());
    let start = Instant::now();
    let mut handled = 0usize;
    loop {
        match listener.accept() {
            Ok((stream, _)) => {
                let p = peer::identify(&stream)?;
                check(&mut db).await?;
                let req_pressure = pressure::sample_pressure(&mut db)
                    .await
                    .unwrap_or_else(|_| Pressure::zero());
                let mut catalog = Ingress {
                    coordinator: db,
                    ingress: settings.connection("ingress").await?,
                    cut: Cut::None,
                    source: p.source.clone(),
                };
                let res = host::serve_with_admission(
                    stream,
                    p.uid,
                    &mut catalog,
                    &Policy::remote(&p.source),
                    &files(),
                    &worker()?,
                    |prio| shedder.admit(prio, req_pressure),
                )
                .await;
                pressure::persist_shedder(
                    Path::new(pressure::SHEDDER_STATE_PATH),
                    &shedder.snapshot(),
                );
                res?;
                db = catalog.coordinator;
                handled += 1;
                if handled >= MAX_TICK_REQUESTS || stopping() {
                    return Ok(());
                }
            }
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                if handled > 0 || stopping() || start.elapsed() > Duration::from_secs(2) {
                    return Ok(());
                }
                std::thread::sleep(Duration::from_millis(2));
            }
            Err(e) => return Err(e.into()),
        }
    }
}
async fn process_one(
    settings: &Settings,
    shedder: &SharedShedder,
    backoff: &mut queue_guard::QueueBackoff,
) -> Result<bool> {
    let mut db = settings.connection("coordinator").await?;
    let p = pressure::sample_pressure(&mut db)
        .await
        .unwrap_or_else(|_| Pressure::zero());
    // P0 lease reaping always runs and preserves D07 (not_sent only).
    let _ = shedder.admit(Priority::P0, p);
    if let Err(e) = pg::queue::reap_expired(&mut db, &digest(&json!("reap"))).await {
        eprintln!("reap_expired skipped error={e}");
    }
    let skips = backoff.active_skips(Instant::now());
    if pg::queue::next_skipping(&mut db, &skips).await?.is_none() {
        pressure::persist_shedder(Path::new(pressure::SHEDDER_STATE_PATH), &shedder.snapshot());
        return Ok(false);
    }
    if shedder.admit(Priority::P2, p).is_err() {
        pressure::persist_shedder(Path::new(pressure::SHEDDER_STATE_PATH), &shedder.snapshot());
        eprintln!("queue shed priority=P2 pressure={:.2}", p.max_ratio());
        return Ok(false);
    }
    pressure::persist_shedder(Path::new(pressure::SHEDDER_STATE_PATH), &shedder.snapshot());
    check(&mut db).await?;
    let skips = backoff.active_skips(Instant::now());
    if let Some(rev) = pg::queue::next_skipping(&mut db, &skips).await? {
        for attempt in 1..=settings.reader_attempts {
            pg::queue::recover(&mut db).await?;
            match build(&mut db, &rev, settings).await {
                Ok(()) => {
                    backoff.clear(&rev);
                    break;
                }
                Err(e) if Error::from_anyhow(&e) == Some(Error::Denied) => {
                    backoff.record_deferred(rev, Instant::now());
                    return Err(e);
                }
                Err(e) if e.downcast_ref::<sqlx::Error>().is_some() => {
                    return Err(e);
                }
                Err(e) => {
                    let reason = match Error::from_anyhow(&e) {
                        Some(Error::CursorConflict) => "CursorConflict",
                        Some(Error::Corrupt) => "Corrupt",
                        _ if attempt < settings.reader_attempts => continue,
                        _ => "reader_failed",
                    };
                    let closed = pg::queue::interrupted_count(&mut db, &rev, reason).await?;
                    if closed == 0 {
                        backoff.record_deferred(rev, Instant::now());
                    }
                    return Err(e.context(Error::Incomplete));
                }
            }
        }
        return Ok(true);
    }
    Ok(false)
}

// The acquisition is durable. A wakeup is only a hint, including after a lost reply.
fn drain(
    settings: Settings,
    rx: std::sync::mpsc::Receiver<()>,
    shedder: std::sync::Arc<SharedShedder>,
) -> Result<()> {
    let rt = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()?;
    let mut backoff = queue_guard::QueueBackoff::default();
    while !stopping() {
        match rt.block_on(process_one(&settings, &shedder, &mut backoff)) {
            Ok(true) => continue,
            Ok(false) => {}
            Err(e) => eprintln!("queue refused reason={}", reason(&e)),
        }
        if matches!(
            rx.recv_timeout(Duration::from_millis(settings.queue_poll_ms)),
            Err(std::sync::mpsc::RecvTimeoutError::Disconnected)
        ) {
            break;
        }
    }
    Ok(())
}
async fn serve(settings: Settings) -> Result<Value> {
    let paths = ServicePaths::default();
    let writer = File::open(&paths.journal_dir)?;
    writer.try_lock().context(Error::Writer)?;
    let ipc = File::open(&paths.ipc_dir)?;
    ipc.try_lock().context(Error::Writer)?;
    let mut db = settings.connection("coordinator").await?;
    check(&mut db).await?;
    pg::storage::verify(&mut db, &settings.pools()?).await?;
    drop(db);
    let mut listener = listen(&paths.ipc_socket)?;
    let shedder = std::sync::Arc::new(SharedShedder::new());
    let queue_shedder = shedder.clone();
    let queue_settings = settings.clone();
    let (wake, rx) = std::sync::mpsc::sync_channel(1);
    let queue = std::thread::spawn(move || drain(queue_settings, rx, queue_shedder));
    let mut last = None;
    let mut last_orphan_reconcile: Option<Instant> = None;
    while !stopping() {
        if !paths.ipc_socket.try_exists()? {
            listener = listen(&paths.ipc_socket)?;
        }
        ensure!(!queue.is_finished(), "queue");
        let need_reconcile =
            last_orphan_reconcile.is_none_or(|t| t.elapsed() >= ORPHAN_RECONCILE_INTERVAL);
        let result = tick(&listener, &settings, &shedder, need_reconcile).await;
        if need_reconcile && result.is_ok() {
            last_orphan_reconcile = Some(Instant::now());
        }
        let _ = wake.try_send(());
        match result {
            Ok(()) => last = None,
            Err(e) => {
                last_orphan_reconcile = None;
                let reason = reason(&e);
                if last != Some(reason) {
                    eprintln!("service refused reason={reason}");
                }
                last = Some(reason);
                std::thread::sleep(Duration::from_millis(settings.error_backoff_ms));
            }
        }
    }
    drop(wake);
    queue.join().map_err(|_| anyhow::anyhow!("queue"))??;
    fs::remove_file(&paths.ipc_socket)?;
    Ok(json!("stopped"))
}

pub fn reason(e: &anyhow::Error) -> &'static str {
    match Error::from_anyhow(e) {
        Some(
            err @ (Error::Configuration
            | Error::Denied
            | Error::Binding
            | Error::Database
            | Error::Writer
            | Error::Policy
            | Error::Worker
            | Error::Journal
            | Error::Incomplete
            | Error::Migrations
            | Error::Limit
            | Error::Originals
            | Error::Offline
            | Error::BadSchema
            | Error::Stale
            | Error::Conflict),
        ) => err.code(),
        _ => "Unavailable",
    }
}

#[cfg(feature = "fault-injection")]
fn is_client_op(op: &str) -> bool {
    matches!(op, "send" | "status" | "lose")
}

#[cfg(not(feature = "fault-injection"))]
fn is_client_op(op: &str) -> bool {
    matches!(op, "send" | "status")
}

#[cfg(feature = "fault-injection")]
fn is_host_read_op(op: &str) -> bool {
    matches!(op, "host-read" | "lose-read")
}

#[cfg(not(feature = "fault-injection"))]
fn is_host_read_op(op: &str) -> bool {
    op == "host-read"
}

pub async fn run(op: &str) -> Result<Value> {
    unsafe {
        libc::signal(libc::SIGTERM, shutdown as *const () as usize);
        libc::signal(libc::SIGINT, shutdown as *const () as usize);
    }
    let args: Vec<_> = env::args().skip(2).collect();
    let settings = Settings::load()?;
    let paths = ServicePaths::default();
    match op {
        "settings" => Ok(json!(settings)),
        "policy" | "policy-live" => peer::policy(op, &args),
        "revoke-atomic" => revocation::revoke_atomic(settings, &args).await,
        "revoke" => {
            if paths.journal_space().exists() {
                revocation::revoke_atomic(settings, &args).await
            } else {
                peer::policy(op, &args)
            }
        }
        op if is_client_op(op) => peer::client(op, &args),
        "batch-one" if args.len() == 1 => batch::run(&args[0]),
        op if is_host_read_op(op) && args.is_empty() => {
            use std::io::Read;
            let mut raw = Vec::new();
            std::io::stdin().take(1048577).read_to_end(&mut raw)?;
            host::read::exchange(
                std::os::unix::net::UnixStream::connect(&paths.ipc_socket)?,
                &raw,
                cfg!(feature = "fault-injection") && op == "lose-read",
            )
        }
        "serve" => serve(settings).await,
        "live" => {
            live(&paths.ipc_dir, &paths.ipc_socket)?;
            Ok(json!(true))
        }
        "init" | "register" => init(settings, op == "register").await,
        "verify-store" => {
            let mut db = settings.connection("coordinator").await?;
            check(&mut db).await?;
            verify_originals(&mut db, true).await?;
            Ok(json!(true))
        }
        "reconcile" => reconcile(settings).await,
        _ => {
            live(&paths.ipc_dir, &paths.ipc_socket)?;
            let mut db = settings.connection("coordinator").await?;
            let space = check(&mut db).await?;
            match op {
                "library" => {
                    let source = args.first().context(Error::BadSchema)?;
                    ensure!(
                        peer::peers()?.iter().any(|p| p.source == *source),
                        Error::Denied
                    );
                    library::command(&mut db, &Policy::remote(source), &args[1..]).await
                }
                "ready" => {
                    pg::storage::verify(&mut db, &settings.pools()?).await?;
                    metrics(&mut db, &space).await
                }
                "metrics" => observability_report(&mut db, &space).await,
                "storage" => pg::storage::usage(&mut db).await,
                "storage-bloat" => gc::run_storage_bloat(&mut db).await,
                "gc-snapshots" => gc::run_gc_snapshots(&mut db, &args).await,
                "snapshot" | "record" | "read" | "search" => {
                    inspect(&mut db, &space, op, &args).await
                }
                _ => anyhow::bail!(Error::BadSchema),
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{is_client_op, is_host_read_op, reason};
    use unidock_model::Error;

    #[test]
    fn reason_maps_typed_errors_even_when_wrapped() {
        assert_eq!(reason(&anyhow::anyhow!(Error::Denied)), "Denied");
        assert_eq!(
            reason(&anyhow::anyhow!(Error::Migrations).context("boot")),
            "migrations"
        );
        assert_eq!(
            reason(&anyhow::anyhow!(Error::CursorConflict)),
            "Unavailable"
        );
        assert_eq!(reason(&anyhow::anyhow!("arbitrary")), "Unavailable");
    }

    #[test]
    fn fault_injection_ops_are_feature_gated() {
        assert!(is_client_op("send"));
        assert!(is_client_op("status"));
        assert!(is_host_read_op("host-read"));
        assert_eq!(is_client_op("lose"), cfg!(feature = "fault-injection"));
        assert_eq!(
            is_host_read_op("lose-read"),
            cfg!(feature = "fault-injection")
        );
    }
}
