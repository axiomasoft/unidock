//! Failed payloads have a separate, explicit grace window. The failure itself
//! remains visible to the operator and eligible for a rebuild.
use super::*;
use unidock_pg::gc::{self, SnapshotGcPolicy};

#[tokio::test]
async fn null_dry_run_is_never_an_apply() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let result = query("SELECT * FROM compact_superseded_snapshots(interval '1 day',1,NULL)")
        .fetch_all(&mut lab.db)
        .await;
    assert!(result.is_err());
    let result = query("SELECT * FROM compact_failed_snapshots(interval '0 days',1,false)")
        .fetch_all(&mut lab.db)
        .await;
    assert!(result.is_err());
    Ok(())
}

// Lab::new subscribes X and Y to both quality changes and head promotion.
// Exercise real delivery and acknowledgement before expecting reclamation.
async fn deliver_pending(lab: &mut Lab) -> Result<()> {
    use unidock_pg::delivery::{apply, events};

    let mut sink = connect(&lab.socket, &lab.sink, "consumer").await?;
    for who in ["X", "Y"] {
        let pending = events(&mut lab.db, who, false).await?;
        assert!(!pending.is_empty());
        for event in pending {
            apply(&mut lab.db, &mut sink, who, &event, &lab.gate, false).await?;
        }
    }
    assert_eq!(
        lab.count("SELECT count(*) FROM wrk_delivery WHERE ack IS NULL")
            .await?,
        0
    );
    Ok(())
}

async fn failed(lab: &mut Lab) -> Result<(Accepted, String, PgConnection)> {
    let r = lab.accept(false).await?;
    let snap = stage(lab, &command(false), &r, Boundary::Put).await?;
    assert!(abort_building_snapshot(&mut lab.db, 1, &snap, "operator_abort").await?);
    let mut admin = connect(&lab.socket, &lab.fs, "postgres").await?;
    query("UPDATE fs.lib_snapshot SET lifecycle_updated_at=clock_timestamp()-interval '31 days'")
        .execute(&mut admin)
        .await?;
    deliver_pending(lab).await?;
    Ok((r, snap, admin))
}

fn apply() -> SnapshotGcPolicy {
    SnapshotGcPolicy {
        dry_run: false,
        ..Default::default()
    }
}

#[tokio::test]
async fn failed_payload_requires_explicit_grace_and_consent() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let (r, snap, mut admin) = failed(&mut lab).await?;
    let count = lab.count("SELECT count(*) FROM wrk_event").await?;
    assert!(
        gc::compact_failed(&mut lab.db, &apply())
            .await?
            .items
            .is_empty()
    );
    query("UPDATE fs.lib_snapshot SET retention_policy='compact_superseded'")
        .execute(&mut admin)
        .await?;
    // Changing consent restarts the window. Age the fixture only after that change.
    assert!(
        gc::compact_failed(&mut lab.db, &apply())
            .await?
            .items
            .is_empty()
    );
    query("UPDATE fs.lib_snapshot SET lifecycle_updated_at=clock_timestamp()-interval '31 days'")
        .execute(&mut admin)
        .await?;
    let later = SnapshotGcPolicy {
        older_than_days: 32,
        ..apply()
    };
    assert!(
        gc::compact_failed(&mut lab.db, &later)
            .await?
            .items
            .is_empty()
    );
    assert!(
        gc::compact_superseded(&mut lab.db, &apply())
            .await?
            .items
            .is_empty()
    );
    let planned = gc::compact_failed(&mut lab.db, &SnapshotGcPolicy::default()).await?;
    assert!(planned.dry_run);
    assert_eq!(planned.total_blocks, 1);
    assert_eq!(planned.items[0].snap, snap);
    assert_eq!(lab.count("SELECT count(*) FROM lib_block").await?, 1);
    let result = gc::compact_failed(&mut lab.db, &apply()).await?;
    assert_eq!(result.total_blocks, 1);
    assert_eq!(result.total_bytes_reclaimed, planned.total_bytes_reclaimed);
    assert_eq!(lab.count("SELECT count(*) FROM lib_block").await?, 0);
    assert_eq!(lab.count("SELECT count(*) FROM wrk_event").await?, count);
    assert_eq!(
        lab.count(
            "SELECT count(*) FROM lib_snapshot WHERE state='failed' AND reason='operator_abort'"
        )
        .await?,
        1
    );
    assert_eq!(
        gc::bloat_summary(&mut lab.db).await?.total_bytes_reclaimed,
        result.total_bytes_reclaimed
    );
    assert!(
        gc::compact_failed(&mut lab.db, &apply())
            .await?
            .items
            .is_empty()
    );
    let spec = reader_spec(&lab.worker)?;
    let mut args = vec!["failed".to_owned(), "rev".into(), r.rev, "1".into()];
    let ticket = unidock_pg::rebuild::command(&mut lab.db, &lab.gate, &spec, &args).await?;
    args.extend(["--apply".into(), ticket["ticket"].as_str().unwrap().into()]);
    unidock_pg::rebuild::command(&mut lab.db, &lab.gate, &spec, &args).await?;
    let address = lab.build(false, false).await?;
    assert_ne!(address.snap, snap);
    assert_eq!(lab.cell(false, &address).await?["cache"]["lexeme"], "600");
    Ok(())
}

#[tokio::test]
async fn resync_wins_before_collection_and_unacked_payload_remains() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let (_, _, mut admin) = failed(&mut lab).await?;
    query("UPDATE fs.lib_gate SET retention_policy='compact_superseded'")
        .execute(&mut admin)
        .await?;
    query("SELECT subscribe(1,'pending',1,ARRAY['block.stored','revision.revoked'])")
        .execute(&mut lab.db)
        .await?;
    let mut collector = connect(&lab.socket, &lab.fs, "coordinator").await?;
    let pid: i32 = query_scalar("SELECT pg_backend_pid()")
        .fetch_one(&mut collector)
        .await?;
    let mut tx = lab.db.begin().await?;
    query("SELECT * FROM resync(1,'pending',NULL,100)")
        .fetch_one(&mut *tx)
        .await?;
    let policy = apply();
    let collect = gc::compact_failed(&mut collector, &policy);
    tokio::pin!(collect);
    tokio::select! {
        r=&mut collect => anyhow::bail!("GC crossed concurrent resync: {:?}",r?.snapshots_matched),
        blocked=wait_for_blocked(&mut tx,pid)=>blocked?,
    }
    tx.commit().await?;
    assert!(collect.await?.items.is_empty());
    assert_eq!(
        lab.count("SELECT count(*) FROM wrk_delivery WHERE ack IS NULL AND consumer='pending'")
            .await?,
        1
    );
    assert_eq!(lab.count("SELECT count(*) FROM lib_block").await?, 1);
    Ok(())
}

#[tokio::test]
async fn gc_locks_the_receiving_source_and_preserves_a_pin() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let (_, snap, mut admin) = failed(&mut lab).await?;
    query("UPDATE fs.lib_gate SET retention_policy='compact_superseded'")
        .execute(&mut admin)
        .await?;
    let mut collector = connect(&lab.socket, &lab.fs, "coordinator").await?;
    let pid: i32 = query_scalar("SELECT pg_backend_pid()")
        .fetch_one(&mut collector)
        .await?;
    let mut tx = lab.db.begin().await?;
    query("SELECT gate_lock_doc_shared(a.source,r.doc) FROM lib_acquisition a JOIN lib_revision r USING(rev)")
        .fetch_one(&mut *tx).await?;
    let policy = apply();
    let collect = gc::compact_failed(&mut collector, &policy);
    tokio::pin!(collect);
    tokio::select! {
        r=&mut collect => anyhow::bail!("wrong document key: {:?}",r?.snapshots_matched),
        blocked=wait_for_blocked(&mut tx,pid)=>blocked?,
    }
    tx.commit().await?;
    assert_eq!(collect.await?.total_blocks, 1);
    let mut other = Lab::new(false).await?;
    let (_, pinned, mut db) = failed(&mut other).await?;
    assert_ne!(pinned, snap);
    query("UPDATE fs.lib_snapshot SET retention_policy='compact_superseded',pin_reason='hold'")
        .execute(&mut db)
        .await?;
    query("UPDATE fs.lib_snapshot SET lifecycle_updated_at=clock_timestamp()-interval '31 days'")
        .execute(&mut db)
        .await?;
    assert!(
        gc::compact_failed(&mut other.db, &policy)
            .await?
            .items
            .is_empty()
    );
    assert_eq!(other.count("SELECT count(*) FROM lib_block").await?, 1);
    Ok(())
}

#[tokio::test]
async fn old_scope_preserves_head_and_resets_transaction_guard() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let old = lab.build(false, false).await?;
    let mut admin = connect(&lab.socket, &lab.fs, "postgres").await?;
    query("UPDATE fs.lib_gate SET retention_policy='compact_superseded'")
        .execute(&mut admin)
        .await?;
    let spec = reader_spec(&lab.worker)?;
    let mut args = vec![
        "sealed".to_string(),
        "rev".into(),
        old.rev.clone(),
        "1".into(),
    ];
    let preview = unidock_pg::rebuild::command(&mut lab.db, &lab.gate, &spec, &args).await?;
    args.extend(["--apply".into(), preview["ticket"].as_str().unwrap().into()]);
    unidock_pg::rebuild::command(&mut lab.db, &lab.gate, &spec, &args).await?;
    let new = lab.build(false, false).await?;
    let preview = SnapshotGcPolicy {
        older_than_days: 0,
        ..Default::default()
    };
    assert!(
        gc::compact_superseded(&mut lab.db, &preview)
            .await?
            .items
            .is_empty()
    );
    deliver_pending(&mut lab).await?;
    let mut forged = lab.db.begin().await?;
    query("SET LOCAL unidock.allow_snapshot_gc='on'")
        .execute(&mut *forged)
        .await?;
    assert!(query("UPDATE lib_snapshot SET state='pruned',pruned_at=clock_timestamp(), pruned_reason='forged' WHERE snap=$1")
        .bind(&old.snap).execute(&mut *forged).await.is_err());
    forged.rollback().await?;
    let mut tx = lab.db.begin().await?;
    let policy = SnapshotGcPolicy {
        older_than_days: 0,
        ..apply()
    };
    let result = gc::compact_superseded(&mut tx, &policy).await?;
    assert_eq!(result.snapshots_matched, 1);
    assert_eq!(result.items[0].snap, old.snap);
    let guard: bool =
        query_scalar("SELECT coalesce(current_setting('unidock.allow_snapshot_gc',true),'')='on'")
            .fetch_one(&mut *tx)
            .await?;
    assert!(!guard);
    tx.commit().await?;
    assert_eq!(lab.cell(false, &new).await?["cache"]["lexeme"], "600");
    assert!(lab.cell(false, &old).await.is_err());
    Ok(())
}

#[tokio::test]
async fn collection_rejects_filtered_views_old_snapshots_and_direct_deletes() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let (_, snap, mut admin) = failed(&mut lab).await?;
    query("UPDATE fs.lib_gate SET retention_policy='compact_superseded'")
        .execute(&mut admin)
        .await?;
    for scope in [
        "SET LOCAL unidock.tenant='lab'",
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ",
    ] {
        let mut tx = lab.db.begin().await?;
        query(scope).execute(&mut *tx).await?;
        assert!(gc::compact_failed(&mut tx, &apply()).await.is_err());
        tx.rollback().await?;
    }
    let mut tx = lab.db.begin().await?;
    query("SET LOCAL unidock.allow_snapshot_gc='on'")
        .execute(&mut *tx)
        .await?;
    assert!(
        query("DELETE FROM lib_block WHERE snap=$1")
            .bind(&snap)
            .execute(&mut *tx)
            .await
            .is_err()
    );
    tx.rollback().await?;
    assert_eq!(lab.count("SELECT count(*) FROM lib_block").await?, 1);
    let planned = gc::compact_failed(&mut lab.db, &SnapshotGcPolicy::default()).await?;
    assert_eq!(planned.total_blocks, 1);
    Ok(())
}

#[tokio::test]
async fn collection_never_aborts_an_expired_build() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let rev = lab.accept(false).await?;
    let snap = stage(&mut lab, &command(false), &rev, Boundary::Put).await?;
    let mut admin = connect(&lab.socket, &lab.fs, "postgres").await?;
    query("UPDATE fs.lib_snapshot SET retention_policy='compact_superseded',lifecycle_updated_at=clock_timestamp()-interval '31 days'")
        .execute(&mut admin)
        .await?;
    assert!(
        gc::compact_failed(&mut lab.db, &apply())
            .await?
            .items
            .is_empty()
    );
    assert!(
        gc::compact_superseded(&mut lab.db, &apply())
            .await?
            .items
            .is_empty()
    );
    assert_eq!(lab.count("SELECT count(*) FROM lib_block").await?, 1);
    assert!(abort_building_snapshot(&mut lab.db, 1, &snap, "operator_abort").await?);
    assert!(
        gc::compact_failed(&mut lab.db, &apply())
            .await?
            .items
            .is_empty()
    );
    Ok(())
}

#[tokio::test]
async fn legacy_failure_path_does_not_inherit_the_age_of_a_build() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let rev = lab.accept(false).await?;
    let snap = stage(&mut lab, &command(false), &rev, Boundary::Put).await?;
    let mut admin = connect(&lab.socket, &lab.fs, "postgres").await?;
    query("UPDATE fs.lib_snapshot SET lifecycle_updated_at=clock_timestamp()-interval '31 days'")
        .execute(&mut admin)
        .await?;
    // The prepared abort_snapshot and interrupt.sql do not set a lifecycle timestamp.
    query("UPDATE lib_snapshot SET state='failed', reason='reader' WHERE snap=$1")
        .bind(&snap)
        .execute(&mut lab.db)
        .await?;
    assert_eq!(
        lab.count(
            "SELECT count(*) FROM lib_snapshot WHERE state='failed' AND lifecycle_updated_at < clock_timestamp()-interval '30 days'"
        ).await?,
        0
    );
    Ok(())
}

#[tokio::test]
async fn changing_consent_restarts_grace_and_coordinator_cannot_backdate() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let (_, snap, _admin) = failed(&mut lab).await?;
    query("UPDATE fs.lib_snapshot SET retention_policy='compact_superseded' WHERE snap=$1")
        .bind(&snap)
        .execute(&mut lab.db)
        .await?;
    assert!(
        gc::compact_failed(&mut lab.db, &apply())
            .await?
            .items
            .is_empty()
    );
    assert!(query("UPDATE lib_snapshot SET lifecycle_updated_at=clock_timestamp()-interval '31 days' WHERE snap=$1")
        .bind(&snap).execute(&mut lab.db).await.is_err());
    for age in [
        "1 microsecond",
        "36 hours",
        "36501 days",
        "1 month -29 days",
    ] {
        assert!(
            query("SELECT * FROM compact_failed_snapshots($1::interval,1,false)")
                .bind(age)
                .fetch_all(&mut lab.db)
                .await
                .is_err(),
            "{age}"
        );
    }
    assert_eq!(lab.count("SELECT count(*) FROM lib_block").await?, 1);
    Ok(())
}
