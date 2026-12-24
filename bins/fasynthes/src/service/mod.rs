use anyhow::{Context, Result, ensure};
use fasynthes_core::{OriginalStore, PolicyGate};
use fasynthes_fasynthes::Runtime;
use fasynthes_io::{Files, Worker, host, policy_client::Policy, record};
use fasynthes_model::*;
use fasynthes_pg::{self as pg, Cut, Ingress, installation as install};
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
mod batch;
pub mod library;
mod peer;
mod settings;
mod state;
use settings::Settings;
use state::*;

const SOCKET: &str = "/ipc/library.sock";
static STOP: AtomicBool = AtomicBool::new(false);
extern "C" fn shutdown(_: libc::c_int) {
    STOP.store(true, Ordering::Relaxed);
}
fn stopping() -> bool {
    STOP.load(Ordering::Relaxed)
}
fn listen(path: &str) -> Result<UnixListener> {
    if let Ok(meta) = fs::symlink_metadata(path) {
        ensure!(
            meta.file_type().is_socket() && meta.uid() == unsafe { libc::getuid() },
            "unsafe socket"
        );
        fs::remove_file(path)?;
    }
    let listener = UnixListener::bind(path)?;
    ensure!(
        unsafe { libc::listen(listener.as_raw_fd(), 8) } == 0,
        "backlog"
    );
    fs::set_permissions(path, fs::Permissions::from_mode(0o660))?;
    listener.set_nonblocking(true)?;
    Ok(listener)
}
fn live(dir: &str, path: &str) -> Result<()> {
    let file = File::open(dir)?;
    ensure!(
        matches!(file.try_lock(), Err(fs::TryLockError::WouldBlock))
            && fs::symlink_metadata(path)?.file_type().is_socket(),
        "offline"
    );
    Ok(())
}
async fn build(db: &mut PgConnection, rev: &str) -> Result<()> {
    let (source, c, r) = pg::binding(db, rev).await?;
    let gate = Policy::remote(&source);
    Runtime {
        db,
        files: &files(),
        worker: &worker()?,
        policy: &gate,
    }
    .build(&c, &r, false)
    .await?;
    Ok(())
}
async fn tick(listener: &UnixListener, settings: Settings) -> Result<()> {
    let mut db = settings.connection("coordinator").await?;
    check(&mut db).await?;
    // Resolve uncertain G1 under the writer lock. Never unlink a known replica,
    // including lost or disputed copies. Account for space only after unlink.
    let mut tx = sqlx::Connection::begin(&mut db).await?;
    sqlx::query("SELECT epoch FROM gate FOR UPDATE")
        .execute(&mut *tx)
        .await?;
    let orphans: Vec<String> = query_scalar(
        "SELECT token::text FROM allocation WHERE released_by IS NULL
        AND NOT EXISTS(SELECT FROM replica WHERE object_id=token)",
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
    let start = Instant::now();
    loop {
        match listener.accept() {
            Ok((stream, _)) => {
                let p = peer::identify(&stream)?;
                check(&mut db).await?;
                let mut catalog = Ingress {
                    coordinator: db,
                    ingress: settings.connection("ingress").await?,
                    cut: Cut::None,
                    source: p.source.clone(),
                };
                return host::serve(
                    stream,
                    p.uid,
                    &mut catalog,
                    &Policy::remote(&p.source),
                    &files(),
                    &worker()?,
                )
                .await;
            }
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                if stopping() || start.elapsed() > Duration::from_secs(2) {
                    return Ok(());
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(e) => return Err(e.into()),
        }
    }
}
async fn process_one(settings: Settings) -> Result<bool> {
    let mut db = settings.connection("coordinator").await?;
    if pg::queue::next(&mut db).await?.is_none() {
        return Ok(false);
    }
    check(&mut db).await?;
    if let Some(rev) = pg::queue::next(&mut db).await? {
        for attempt in 1..=settings.reader_attempts {
            pg::queue::recover(&mut db).await?;
            match build(&mut db, &rev).await {
                Ok(()) => break,
                Err(e)
                    if e.downcast_ref::<sqlx::Error>().is_some() || e.to_string() == "Denied" =>
                {
                    return Err(e);
                }
                Err(e) => {
                    let reason = match e.to_string().as_str() {
                        "CursorConflict" => "CursorConflict",
                        "Corrupt" => "Corrupt",
                        _ if attempt < settings.reader_attempts => continue,
                        _ => "reader_failed",
                    };
                    pg::queue::interrupted(&mut db, &rev, reason).await?;
                    return Err(e.context("incomplete"));
                }
            }
        }
        return Ok(true);
    }
    Ok(false)
}

// The acquisition is durable. A wakeup is only a hint, including after a lost reply.
fn drain(settings: Settings, rx: std::sync::mpsc::Receiver<()>) -> Result<()> {
    let rt = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()?;
    while !stopping() {
        match rt.block_on(process_one(settings)) {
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
    let writer = File::open("/journal")?;
    writer.try_lock().context("writer")?;
    let ipc = File::open("/ipc")?;
    ipc.try_lock().context("writer")?;
    let mut db = settings.connection("coordinator").await?;
    check(&mut db).await?;
    pg::storage::verify(&mut db, &settings.pools()?).await?;
    drop(db);
    let mut listener = listen(SOCKET)?;
    let (wake, rx) = std::sync::mpsc::sync_channel(1);
    let queue = std::thread::spawn(move || drain(settings, rx));
    let mut last = None;
    while !stopping() {
        if !Path::new(SOCKET).try_exists()? {
            listener = listen(SOCKET)?;
        }
        ensure!(!queue.is_finished(), "queue");
        let result = tick(&listener, settings).await;
        let _ = wake.try_send(());
        match result {
            Ok(()) => last = None,
            Err(e) => {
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
    fs::remove_file(SOCKET)?;
    Ok(json!("stopped"))
}

pub fn reason(e: &anyhow::Error) -> &'static str {
    match e.to_string().as_str() {
        "configuration" => "configuration",
        "Denied" => "Denied",
        "binding" => "binding",
        "database" => "database",
        "writer" => "writer",
        "policy" => "policy",
        "worker" => "worker",
        "journal" => "journal",
        "incomplete" => "incomplete",
        "migration mismatch" => "migrations",
        "Limit" => "Limit",
        "originals" => "originals",
        "offline" => "offline",
        "BadSchema" => "BadSchema",
        "Stale" => "Stale",
        "Conflict" => "Conflict",
        _ => "Unavailable",
    }
}

pub async fn run(op: &str) -> Result<Value> {
    unsafe {
        libc::signal(libc::SIGTERM, shutdown as *const () as usize);
        libc::signal(libc::SIGINT, shutdown as *const () as usize);
    }
    let args: Vec<_> = env::args().skip(2).collect();
    let settings = Settings::load()?;
    match op {
        "settings" => Ok(json!(settings)),
        "policy" | "policy-live" | "revoke" => peer::policy(op, &args),
        "send" | "status" | "lose" => peer::client(op, &args),
        "batch-one" if args.len() == 1 => batch::run(&args[0]),
        "host-read" | "lose-read" if args.is_empty() => {
            use std::io::Read;
            let mut raw = Vec::new();
            std::io::stdin().take(1048577).read_to_end(&mut raw)?;
            host::read::exchange(
                std::os::unix::net::UnixStream::connect(SOCKET)?,
                &raw,
                op == "lose-read",
            )
        }
        "serve" => serve(settings).await,
        "live" => {
            live("/ipc", SOCKET)?;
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
            live("/ipc", SOCKET)?;
            let mut db = settings.connection("coordinator").await?;
            let space = check(&mut db).await?;
            match op {
                "library" => {
                    let source = args.first().context("BadSchema")?;
                    ensure!(peer::peers()?.iter().any(|p| p.source == *source), "Denied");
                    library::command(&mut db, &Policy::remote(source), &args[1..]).await
                }
                "ready" => {
                    pg::storage::verify(&mut db, &settings.pools()?).await?;
                    metrics(&mut db, &space).await
                }
                "storage" => pg::storage::usage(&mut db).await,
                "snapshot" | "record" | "read" | "search" => {
                    inspect(&mut db, &space, op, &args).await
                }
                _ => anyhow::bail!("BadSchema"),
            }
        }
    }
}
