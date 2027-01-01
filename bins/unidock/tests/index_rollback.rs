//! Exercise the operator command against disposable, real PostgreSQL publications.
mod support;
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use sqlx::PgConnection;
use support::{Lab, command, packet};
use unidock_cli::Runtime;
use unidock_io::{Worker, policy_client::Policy};
use unidock_model::{Accepted, Error, hash};
use unidock_pg::{self as pg, Cut, search::Lookup};

#[path = "../src/service/library.rs"]
mod operator;

// Only the unrelated rebuild command may request a worker from the service.
fn worker() -> Result<Worker> {
    anyhow::bail!("index rollback must not launch a document reader")
}

async fn add(lab: &mut Lab, id: usize) -> Result<()> {
    let mut c = command(id == 1);
    c.delivery_key = format!("rollback-{id}");
    c.external.object_key = c.delivery_key.clone();
    let data = format!("marker {id}\n").into_bytes();
    c.bytes = data.len() as u64;
    c.sha = hash(&data);
    let response = lab
        .exchange(packet(&c, false), Some(data), Cut::None, false)
        .await?;
    ensure!(response["status"] == "ok");
    let r: Accepted = serde_json::from_value(response["data"].clone())?;
    Runtime {
        db: &mut lab.db,
        files: &lab.files,
        worker: &lab.worker,
        policy: &lab.gate,
    }
    .build(&c, &r, false)
    .await?;
    Ok(())
}

async fn publish(lab: &mut Lab) -> Result<i64> {
    let result = operator::command(&mut lab.db, &lab.gate, &["index".into()]).await?;
    result["generation"].as_i64().context("missing generation")
}

async fn rollback(lab: &mut Lab, expected: i64) -> Result<i64> {
    let args = ["rollback-index".into(), expected.to_string()];
    let result = operator::command(&mut lab.db, &lab.gate, &args).await?;
    result["generation"]
        .as_i64()
        .context("missing rollback generation")
}

async fn lookup(lab: &mut Lab, limit: u32, cursor: Option<&str>) -> Result<Value> {
    let q: Lookup =
        serde_json::from_value(json!({"mode":"literal","term":"marker","limit":limit}))?;
    pg::search::Library {
        permit: &lab.gate.library()?,
        policy: &lab.gate,
    }
    .lookup(&mut lab.db, &q, cursor)
    .await
}

async fn assert_active(lab: &mut Lab, active: i64) -> Result<()> {
    assert_eq!(
        lab.count("SELECT active_index FROM lib_gate").await?,
        active
    );
    assert_eq!(
        lab.count("SELECT count(*) FROM srch_generation WHERE state='published'")
            .await?,
        1
    );
    Ok(())
}

#[tokio::test]
async fn rollback_republishes_prior_cut_with_fresh_cursors_and_live_rights() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    add(&mut lab, 1).await?;
    add(&mut lab, 2).await?;
    let previous = publish(&mut lab).await?;
    let prior = lookup(&mut lab, 1, None).await?;
    let saved = prior["cursor"].as_str().context("prior cursor")?;
    add(&mut lab, 3).await?;
    let current = publish(&mut lab).await?;
    assert_eq!(lookup(&mut lab, 50, None).await?["found"], 3);
    let latest = lookup(&mut lab, 1, None).await?;
    let stale = latest["cursor"].as_str().context("latest cursor")?;
    lab.reconnect().await?;
    let restored = rollback(&mut lab, current).await?;
    ensure!(restored > current && current > previous);
    assert_active(&mut lab, restored).await?;
    for old in [saved, stale] {
        assert!(lookup(&mut lab, 1, Some(old)).await.is_err());
    }
    let first = lookup(&mut lab, 1, None).await?;
    assert_eq!(first["generation"], restored);
    assert_eq!(first["index_lag"]["cut"], prior["index_lag"]["cut"]);
    assert_eq!(first["index_lag"]["heads"], 1);
    assert_eq!(first["unknown_remainder"], true);
    let token = first["cursor"].as_str().context("new cursor")?;
    let second = lookup(&mut lab, 1, Some(token)).await?;
    assert_eq!(second["found"], 1);
    assert_ne!(first["hits"][0]["rev"], second["hits"][0]["rev"]);
    assert_eq!(second["more"], false);
    assert!(rollback(&mut lab, current).await.is_err());
    assert_active(&mut lab, restored).await?;
    lab.revoke().await?;
    let permitted = lookup(&mut lab, 50, None).await?;
    assert_eq!(permitted["found"], 1);
    assert_eq!(permitted["hits"][0]["title"], "rollback-2");
    assert_eq!(permitted["index_lag"]["heads"], 1);
    let latest = publish(&mut lab).await?;
    let caught = lookup(&mut lab, 50, None).await?;
    assert_eq!(caught["generation"], latest);
    assert_eq!(caught["found"], 2);
    assert_eq!(caught["index_lag"]["heads"], 0);
    Ok(())
}

#[tokio::test]
async fn rollback_cannot_revive_a_cursor_even_without_catalog_changes() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    add(&mut lab, 1).await?;
    add(&mut lab, 2).await?;
    let previous = publish(&mut lab).await?;
    let page = lookup(&mut lab, 1, None).await?;
    let saved = page["cursor"].as_str().context("missing cursor")?;
    let current = publish(&mut lab).await?;
    let restored = rollback(&mut lab, current).await?;
    ensure!(restored > current && current > previous);
    assert!(lookup(&mut lab, 1, Some(saved)).await.is_err());
    let latest = lookup(&mut lab, 1, None).await?;
    assert_eq!(latest["index_lag"], page["index_lag"]);
    assert_eq!(latest["hits"], page["hits"]);
    assert_ne!(latest["cursor"], page["cursor"]);
    Ok(())
}

#[tokio::test]
async fn rollback_refuses_a_missing_predecessor_or_changed_authority() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    add(&mut lab, 1).await?;
    let initial = publish(&mut lab).await?;
    let err = rollback(&mut lab, initial).await.unwrap_err();
    ensure!(matches!(err.downcast_ref(), Some(Error::Stale)), "{err}");
    assert_active(&mut lab, initial).await?;
    let active = publish(&mut lab).await?;
    let restricted = lab.gate.0.join("restricted");
    std::fs::write(&restricted, "part1-row1\n")?;
    let err = rollback(&mut lab, active).await.unwrap_err();
    ensure!(matches!(err.downcast_ref(), Some(Error::Denied)), "{err}");
    std::fs::remove_file(restricted)?;
    assert_active(&mut lab, active).await?;
    lab.revoke().await?;
    let err = rollback(&mut lab, active).await.unwrap_err();
    ensure!(
        matches!(err.downcast_ref(), Some(Error::Denied | Error::Stale)),
        "{err}"
    );
    assert_active(&mut lab, active).await?;
    assert_eq!(lookup(&mut lab, 50, None).await?["found"], 0);
    Ok(())
}

#[tokio::test]
async fn rollback_fails_closed_after_previous_membership_was_cleaned() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    add(&mut lab, 1).await?;
    publish(&mut lab).await?;
    let previous = publish(&mut lab).await?;
    add(&mut lab, 2).await?;
    let active = publish(&mut lab).await?;
    // Remove only the previous reference. Both surviving generations still
    // point directly to the original immutable entry, which remains readable.
    let mut admin = pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    let deleted = sqlx::query("DELETE FROM fs.srch_index_member WHERE gen=$1 AND entry_gen<>gen")
        .bind(previous)
        .execute(&mut admin)
        .await?;
    assert_eq!(deleted.rows_affected(), 1);
    let err = rollback(&mut lab, active).await.unwrap_err();
    ensure!(
        matches!(err.downcast_ref(), Some(Error::Corrupt | Error::Stale)),
        "{err}"
    );
    assert_active(&mut lab, active).await?;
    assert_eq!(lookup(&mut lab, 50, None).await?["found"], 2);
    Ok(())
}
