//! OQ-02. Run explicitly on a disposable tests/cluster.sh database.
#[path = "index_load/archive.rs"]
mod archive;
mod support;

use anyhow::{Result, ensure};
use serde_json::{Value, json};
use std::time::Instant;
use support::Lab;
use unidock_pg::search::{Library, Lookup};

async fn lookup(lab: &mut Lab, term: &str) -> Result<Value> {
    let q: Lookup = serde_json::from_value(json!({"mode":"literal","term":term,"limit":50}))?;
    Library {
        permit: &lab.gate.library()?,
        policy: &lab.gate,
    }
    .lookup(&mut lab.db, &q, None)
    .await
}

fn p95(samples: &mut [u128]) -> u128 {
    samples.sort_unstable();
    samples[(samples.len() * 95).div_ceil(100) - 1]
}

#[tokio::test]
#[ignore = "OQ-02 synthetic PostgreSQL archive"]
async fn archive_cost() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let size = std::env::var("FS_ARCHIVE_SIZE")
        .unwrap_or_else(|_| "100000".to_owned())
        .parse::<usize>()?;
    ensure!((100..=100000).contains(&size) && size.is_multiple_of(100));
    let now = Instant::now();
    archive::populate(&mut lab, size).await?;
    let bytes = lab
        .count("SELECT pg_database_size(current_database())")
        .await?;
    println!(
        "archive rows={size} db_bytes={bytes} seed_ms={}",
        now.elapsed().as_millis()
    );
    ensure!(bytes < 4_000_000_000);
    let first = archive::library_cost(&mut lab, size, 0).await;
    archive::pressure(&mut lab, size).await?;
    first?;
    archive::measure(&mut lab, size).await?;
    archive::walk(&mut lab, size).await?;
    Ok(())
}

#[path = "index_load/stream.rs"]
mod stream;
