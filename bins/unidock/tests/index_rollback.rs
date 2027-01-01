//! Exercise the operator command against disposable, real PostgreSQL publications.
mod support;
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use support::{Lab, command, packet};
use unidock_cli::Runtime;
use unidock_model::{Accepted, Error, hash};
use unidock_pg::{self as pg, Cut, search::Lookup};

#[path = "../src/service/library/index.rs"]
mod operator;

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
    assert_eq!(lab.count("SELECT count(*) FROM lib_audit WHERE action='rollback_index' AND actor='lab' AND decision='published'").await?,1);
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

#[tokio::test]
async fn switch_function_rejects_a_competitor_even_at_the_same_cut() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    add(&mut lab, 1).await?;
    let initial = publish(&mut lab).await?;
    drop(pg::search::stage(&mut lab.db, &lab.gate).await?);
    let stale = lab
        .count("SELECT gen FROM srch_generation WHERE state='building'")
        .await?;
    let newer = publish(&mut lab).await?;
    ensure!(newer > stale && stale > initial);
    // Exercise the SQL compare-and-swap independently of Staged::switch.
    let err = sqlx::query("SELECT switch_index(1,$1,sha256('test'::bytea))")
        .bind(stale)
        .execute(&mut lab.db)
        .await
        .unwrap_err();
    ensure!(
        err.as_database_error()
            .is_some_and(|e| e.message() == "stale index"),
        "{err}"
    );
    assert_active(&mut lab, newer).await?;
    assert_eq!(
        lab.count("SELECT count(*) FROM srch_generation WHERE state='building'")
            .await?,
        1
    );
    Ok(())
}

#[tokio::test]
async fn rollback_refuses_incomplete_storage_and_leaves_no_partial_publication() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    add(&mut lab, 1).await?;
    let previous = publish(&mut lab).await?;
    let active = publish(&mut lab).await?;
    let mut admin = pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    let deleted = sqlx::query("DELETE FROM fs.srch_entry_tech_ext WHERE gen=$1")
        .bind(previous)
        .execute(&mut admin)
        .await?;
    assert_eq!(deleted.rows_affected(), 1);
    let err = rollback(&mut lab, active).await.unwrap_err();
    let db = err
        .downcast_ref::<sqlx::Error>()
        .and_then(sqlx::Error::as_database_error);
    ensure!(
        db.is_some_and(|e| e.message() == "index was pruned"),
        "{err}"
    );
    assert_active(&mut lab, active).await?;
    assert_eq!(lab.count("SELECT count(*) FROM srch_generation").await?, 2);
    assert_eq!(
        lab.count("SELECT count(*) FROM lib_audit WHERE action='rollback_index'")
            .await?,
        0
    );
    Ok(())
}

#[tokio::test]
async fn rollback_rejects_another_publisher_and_tenant_filtered_connections() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    add(&mut lab, 1).await?;
    publish(&mut lab).await?;
    let active = publish(&mut lab).await?;
    let mut permit = lab.gate.library()?;
    permit.source = "other".into();
    let lib = pg::search::Library {
        permit: &permit,
        policy: &lab.gate,
    };
    let err = lib.rollback_index(&mut lab.db, active).await.unwrap_err();
    ensure!(
        matches!(err.downcast_ref(), Some(Error::Stale | Error::Denied)),
        "{err}"
    );
    assert_active(&mut lab, active).await?;
    sqlx::query("SET unidock.tenant='lab'")
        .execute(&mut lab.db)
        .await?;
    assert!(rollback(&mut lab, active).await.is_err());
    assert_active(&mut lab, active).await?;
    Ok(())
}

#[tokio::test]
async fn publishing_reused_entries_checks_retired_physical_storage() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    add(&mut lab, 1).await?;
    let origin = publish(&mut lab).await?;
    let active = publish(&mut lab).await?;
    let staged = pg::search::stage(&mut lab.db, &lab.gate).await?;
    let mut admin = pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    let deleted = sqlx::query("DELETE FROM fs.srch_part_chunk WHERE gen=$1")
        .bind(origin)
        .execute(&mut admin)
        .await?;
    assert_eq!(deleted.rows_affected(), 1);
    let lib = pg::search::Library {
        permit: &lab.gate.library()?,
        policy: &lab.gate,
    };
    let err = lib.publish(&mut lab.db, staged).await.unwrap_err();
    let db = err
        .downcast_ref::<sqlx::Error>()
        .and_then(sqlx::Error::as_database_error);
    ensure!(
        db.is_some_and(|e| e.message() == "index was pruned"),
        "{err}"
    );
    assert_active(&mut lab, active).await?;
    Ok(())
}

#[tokio::test]
async fn coordinator_cannot_rebind_a_staged_cut_or_reopen_a_publication() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    add(&mut lab, 1).await?;
    publish(&mut lab).await?;
    let active = publish(&mut lab).await?;
    drop(pg::search::stage(&mut lab.db, &lab.gate).await?);
    for command in [
        "UPDATE srch_generation SET state='published', proof=sha256('fake'::bytea),
            storage_totals=ARRAY[0] WHERE state='building'",
        "UPDATE srch_generation SET proof=sha256('fake'::bytea) WHERE state='building'",
        "UPDATE lib_gate SET active_index=NULL",
        "UPDATE srch_generation SET parent_gen=NULL WHERE state='building'",
        "UPDATE srch_generation SET cut=cut+1 WHERE state='building'",
        "UPDATE srch_generation SET built_by='other' WHERE state='building'",
        "UPDATE srch_generation SET storage_totals=NULL WHERE state='retired'",
        "UPDATE srch_generation SET state='published' WHERE state='retired'",
        "UPDATE srch_generation SET state='building' WHERE state='published'",
    ] {
        ensure!(
            sqlx::query(command).execute(&mut lab.db).await.is_err(),
            "{command}"
        );
    }
    assert_active(&mut lab, active).await?;
    Ok(())
}
