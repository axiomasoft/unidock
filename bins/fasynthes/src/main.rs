use anyhow::{Context, Result, ensure};
use fasynthes_core::PolicyGate;
use fasynthes_io::{Files, Worker, host, policy_client::Policy};
use fasynthes_pg::{Cut, Ingress, connect, ready};
use std::{env, os::unix::net::UnixListener, path::PathBuf};

mod service;
#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let op = env::args().nth(1).context("operation")?;
    if env::var_os("FS_LAB").is_none() {
        match service::run(&op).await {
            Ok(result) => {
                if !result.is_null() {
                    println!("{result}");
                }
                if result["status"] == "error" {
                    std::process::exit(2)
                }
                return Ok(());
            }
            Err(e) => anyhow::bail!("{}", service::reason(&e)),
        }
    }
    let root = PathBuf::from(env::var("FS_LAB")?);
    let socket = PathBuf::from(env::var("FS_SOCKET")?);
    let database = env::var("FS_DB")?;
    let worker = Worker {
        path: env::current_exe()?.with_file_name("reader-worker"),
        binary: env::var("FS_READER_SHA")?,
        work: root.join("scratch"),
    };
    let policy = Policy::local(root.join("policy"));
    let mut coordinator = connect(&socket, &database, "coordinator").await?;
    let manifest = worker.ready()?;
    ready(&mut coordinator, policy.barrier()?, &manifest).await?;
    let command = env::args().nth(1).context("offline operation")?;
    if command == "library" {
        service::library::command(
            &mut coordinator,
            &policy,
            &env::args().skip(2).collect::<Vec<_>>(),
        )
        .await?;
        return Ok(());
    }
    let simulator = fasynthes_fasynthes::runtime::Simulator {
        steps: root.join("steps"),
        executor: root.join("executor"),
    };
    let pending = simulator.reconcile(&mut coordinator).await?;
    if command == "inspect" {
        serde_json::to_writer(std::io::stdout(), &pending)?;
        return Ok(());
    }
    if command == "read" {
        let (c, a): (fasynthes_model::HostCommand, fasynthes_model::Address) =
            serde_json::from_reader(std::io::Read::take(std::io::stdin(), 1048576))?;
        c.validate()?;
        let permit = policy.require(&c, "read")?;
        let cell = fasynthes_pg::blocks::read(&mut coordinator, &permit, &c, &a).await?;
        serde_json::to_writer(std::io::stdout(), &cell)?;
        return Ok(());
    }
    if command == "ready" {
        return Ok(());
    }
    ensure!(command == "serve-once", "offline only");
    let listener = UnixListener::bind(root.join("ipc/library.sock"))?;
    let ingress = connect(&socket, &database, "ingress").await?;
    let mut db = Ingress {
        source: "lab".into(),
        coordinator,
        ingress,
        cut: Cut::None,
    };
    let files = Files {
        counter: None,
        root: root.join("originals"),
        reads: Default::default(),
    };
    let uid = std::os::unix::fs::MetadataExt::uid(&std::fs::metadata(&root)?);
    host::serve(listener.accept()?.0, uid, &mut db, &policy, &files, &worker).await
}
