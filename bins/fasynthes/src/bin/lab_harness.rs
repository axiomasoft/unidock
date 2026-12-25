//! Feature-gated test harness binary for isolated lab tests (`--features lab`).
//! Never compiled into the production `fasynthes` binary.
#[allow(dead_code)]
#[path = "../../tests/support/simulator.rs"]
mod simulator;

use anyhow::{Context, Result, ensure};
use fasynthes_core::PolicyGate;
use fasynthes_io::{Worker, policy_client::Policy};
use fasynthes_pg::{connect, ready};
use std::{env, path::PathBuf};

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let root = PathBuf::from(env::var("FS_HARNESS_DIR")?);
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
    let command = env::args().nth(1).context("harness operation")?;
    let simulator = simulator::Simulator {
        steps: root.join("steps"),
        executor: root.join("executor"),
    };
    let pending = simulator.reconcile(&mut coordinator).await?;
    match command.as_str() {
        "inspect" => {
            serde_json::to_writer(std::io::stdout(), &pending)?;
            Ok(())
        }
        "read" => {
            let (c, a): (fasynthes_model::HostCommand, fasynthes_model::Address) =
                serde_json::from_reader(std::io::Read::take(std::io::stdin(), 1_048_576))?;
            c.validate()?;
            let permit = policy.require(&c, "read")?;
            let cell = fasynthes_pg::blocks::read(&mut coordinator, &permit, &c, &a).await?;
            serde_json::to_writer(std::io::stdout(), &cell)?;
            Ok(())
        }
        _ => {
            ensure!(false, "unsupported harness command");
            unreachable!()
        }
    }
}
