//! AUD-0002. Exercise both interrupted builds and a running coordinator.
#[path = "epoch_lifecycle/snapshot_gc.rs"]
mod snapshot_gc;
mod support;

use anyhow::{Context, Result, ensure};
use sqlx::{Connection, PgConnection, query, query_scalar};
use std::time::{Duration, Instant};
use support::{Lab, book, command};
use unidock_cli::{
    Runtime,
    queue_guard::{QueueBackoff, drain_one_with},
    reader_spec,
};
use unidock_core::PolicyGate;
use unidock_model::{Accepted, Denial, Error, HostCommand, sha};
use unidock_pg::{Cut, blocks::*, connect, revocation};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Boundary {
    Plan,
    Claim,
    Put,
    FinishPart,
    BeforeSeal,
}

async fn wait_for_blocked(db: &mut PgConnection, pid: i32) -> Result<()> {
    let deadline = Instant::now() + Duration::from_secs(5);
    while !query_scalar::<_, bool>("SELECT pg_backend_pid()=ANY(pg_blocking_pids($1))")
        .bind(pid)
        .fetch_one(&mut *db)
        .await?
    {
        ensure!(Instant::now() < deadline, "lock not observed");
        tokio::task::yield_now().await;
    }
    Ok(())
}

async fn stage(lab: &mut Lab, c: &HostCommand, r: &Accepted, stop: Boundary) -> Result<String> {
    let (snap, _) = start(
        &mut lab.db,
        c,
        r,
        &lab.gate.require(c, "build")?,
        &reader_spec(&lab.worker)?,
    )
    .await?;
    let mut reader = lab.worker.start()?;
    reader.begin(&book()?, Some(&snap))?;
    let mut msg = reader.receive()?;
    while msg["op"] == "Checkpoint" {
        reader.resume(msg["layer"].as_str().context("layer")?)?;
        msg = reader.receive()?;
    }
    let locators = msg["data"]["sheets"].as_array().context("sheets")?;
    ensure!(locators.len() > 1, "multi-part fixture required");
    let epoch = lab.gate.require(c, "plan")?.epoch;
    plan(&mut lab.db, &snap, locators, epoch).await?;
    if !matches!(stop, Boundary::Claim | Boundary::Put) {
        return Ok(snap);
    }
    let part = locators[0]["part"].as_str().context("part")?;
    let msg = reader.receive()?;
    ensure!(msg["op"] == "Part" && msg["part"] == part);
    let lease = claim(&mut lab.db, epoch, &format!("{snap}-{part}")).await?;
    if stop == Boundary::Put {
        reader.lease(&snap, &c.sha, part, lease.fence)?;
        ensure!(reader.receive()?["op"] == "Block");
        let row = reader.body()?;
        put(&mut lab.db, &lease, 0, &row, &bounds(&row), Cut::None).await?;
    }
    Ok(snap)
}

async fn register_allowed(db: &mut PgConnection) -> Result<bool> {
    // Same predicate as service::state::init(register=true), with a new reader.
    Ok(query_scalar(
        "SELECT NOT EXISTS(SELECT FROM fs.lib_snapshot WHERE state='building' AND reader<>$1)",
    )
    .bind(sha("new-reader"))
    .fetch_one(db)
    .await?)
}

async fn assert_aborted(db: &mut PgConnection, snap: &str, reason: &str, epoch: i64) -> Result<()> {
    let ok: bool = query_scalar(
        "SELECT s.state='failed' AND s.reason=$2 AND s.manifest IS NULL
         AND NOT EXISTS (SELECT FROM fs.wrk_job WHERE snap=$1 AND state<>'done'
                         AND (state<>'failed' OR reason IS DISTINCT FROM $2
                              OR worker IS NOT NULL OR expires IS NOT NULL))
         AND NOT EXISTS (SELECT FROM fs.wrk_event WHERE snap=$1 AND kind='snapshot.sealed')
         AND NOT EXISTS (SELECT FROM fs.lib_head WHERE snap=$1)
         AND (SELECT count(*)=1 FROM fs.lib_audit a JOIN fs.wrk_event e USING (epoch, proof)
              WHERE a.action='abort_building_snapshot' AND a.object_id=$1 AND a.decision=$2
              AND e.snap=$1 AND e.kind='quality.changed' AND e.epoch=$3)
         FROM fs.lib_snapshot s WHERE s.snap=$1",
    )
    .bind(snap)
    .bind(reason)
    .bind(epoch)
    .fetch_one(&mut *db)
    .await?;
    assert!(ok);
    assert!(register_allowed(db).await?);
    Ok(())
}

async fn assert_sealed(db: &mut PgConnection, snap: &str) -> Result<()> {
    let sealed: bool = query_scalar(
        "SELECT s.state='sealed' AND EXISTS (SELECT FROM fs.wrk_event
         WHERE snap=$1 AND kind='snapshot.sealed' AND epoch=2)
         AND NOT EXISTS (SELECT FROM fs.wrk_job WHERE snap=$1 AND state<>'done')
         AND EXISTS (SELECT FROM fs.lib_head WHERE snap=$1)
         FROM fs.lib_snapshot s WHERE s.snap=$1",
    )
    .bind(snap)
    .fetch_one(db)
    .await?;
    assert!(sealed);
    Ok(())
}

async fn revoke_at(stop: Boundary, revoke_self: bool) -> Result<()> {
    let mut lab = Lab::new(false).await?;
    // Only the slotted occurrence is on the path revoked by Lab::revoke.
    if !revoke_self {
        lab.accept(true).await?;
    }
    let c = command(revoke_self);
    let b = lab.accept(revoke_self).await?;
    let snap = stage(&mut lab, &c, &b, stop).await?;
    assert!(!register_allowed(&mut lab.db).await?);
    let mut db = connect(&lab.socket, &lab.fs, "coordinator").await?;
    let pid: i32 = query_scalar("SELECT pg_backend_pid()")
        .fetch_one(&mut db)
        .await?;
    let mut runtime = Runtime {
        db: &mut db,
        files: &lab.files.clone(),
        worker: &lab.worker.clone(),
        policy: &lab.gate.clone(),
    };
    let build = runtime.build(&c, &b, false);
    tokio::pin!(build);
    if matches!(stop, Boundary::FinishPart | Boundary::BeforeSeal) {
        // NO KEY UPDATE permits the block FK checks but stalls finish_part's
        // FOR UPDATE. Stop polling the reader until the revoke has committed.
        let mut tx = lab.db.begin().await?;
        query(
            "SELECT FROM fs.lib_part WHERE snap=$1
               ORDER BY CASE WHEN $2 THEN -ordinal ELSE ordinal END LIMIT 1 FOR NO KEY UPDATE",
        )
        .bind(&snap)
        .bind(stop == Boundary::BeforeSeal)
        .fetch_one(&mut *tx)
        .await?;
        tokio::select! {
            blocked = wait_for_blocked(&mut tx, pid) => blocked?,
            _ = &mut build => anyhow::bail!("missed finish_part"),
        }
        tx.commit().await?;
    }
    // The exclusive gate waits for the server-side finish_part to commit.
    lab.revoke().await?;
    let done = lab
        .count("SELECT count(*) FROM wrk_job WHERE state='done'")
        .await?;
    match stop {
        Boundary::FinishPart => assert_eq!(done, 1),
        Boundary::BeforeSeal => assert_eq!(done, lab.count("SELECT count(*) FROM wrk_job").await?),
        _ => assert_eq!(done, 0),
    }
    let stored = lab
        .count("SELECT count(*) FROM wrk_event WHERE kind='block.stored'")
        .await?;
    let result = build.await;
    if revoke_self {
        let err = result.expect_err("revoked build");
        assert_eq!(Error::from_anyhow(&err), Some(Error::Denied));
        assert_aborted(&mut lab.db, &snap, "revoked", 2).await?;
    } else {
        assert_eq!(result?, snap);
        assert_sealed(&mut lab.db, &snap).await?;
        if matches!(stop, Boundary::Claim | Boundary::Put) {
            assert_eq!(
                lab.count("SELECT count(*) FROM wrk_job WHERE epoch=2 AND fence=2")
                    .await?,
                1
            );
        }
    }
    // Completed parts and committed block witnesses must survive either outcome.
    assert_eq!(
        lab.count("SELECT count(*) FROM wrk_job WHERE state='done' AND epoch=1")
            .await?,
        done
    );
    assert_eq!(
        lab.count("SELECT count(*) FROM wrk_event WHERE kind='block.stored' AND epoch=1")
            .await?,
        stored
    );
    Ok(())
}

#[tokio::test]
async fn aud0002_revoke_at_each_build_boundary() -> Result<()> {
    for stop in [
        Boundary::Plan,
        Boundary::Claim,
        Boundary::Put,
        Boundary::FinishPart,
        Boundary::BeforeSeal,
    ] {
        for revoke_self in [false, true] {
            revoke_at(stop, revoke_self)
                .await
                .with_context(|| format!("{stop:?}, self={revoke_self}"))?;
        }
    }
    Ok(())
}

#[tokio::test]
async fn operator_abort_is_audited_once_and_leaves_sealed_intact() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let restricted: bool = query_scalar(
        "SELECT count(*)=2 AND bool_and(has_function_privilege('fs_coordinator', p.oid, 'EXECUTE')
         AND NOT EXISTS (SELECT FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner)))
                         WHERE grantee=0 AND privilege_type='EXECUTE'))
         FROM pg_proc p WHERE pronamespace='fs'::regnamespace
         AND proname IN ('abort_building_snapshot', 'transfer_snapshot_epoch')",
    )
    .fetch_one(&mut lab.db)
    .await?;
    assert!(restricted);
    let sealed = lab.build(false, false).await?.snap;
    let b = lab.accept(true).await?;
    let snap = stage(&mut lab, &command(true), &b, Boundary::Claim).await?;
    assert!(abort_building_snapshot(&mut lab.db, 1, &snap, "operator_abort").await?);
    assert!(!abort_building_snapshot(&mut lab.db, 1, &snap, "again").await?);
    assert!(!abort_building_snapshot(&mut lab.db, 1, &sealed, "operator_abort").await?);
    assert_aborted(&mut lab.db, &snap, "operator_abort", 1).await?;
    assert_eq!(
        lab.count("SELECT count(*) FROM lib_audit WHERE action='abort_building_snapshot'")
            .await?,
        1
    );
    let closed: bool = query_scalar(
        "SELECT count(*)>1 AND bool_and(state='failed') FROM fs.wrk_job WHERE snap=$1",
    )
    .bind(snap)
    .fetch_one(&mut lab.db)
    .await?;
    assert!(closed);
    let intact: bool = query_scalar(
        "SELECT state='sealed' AND manifest IS NOT NULL FROM lib_snapshot WHERE snap=$1",
    )
    .bind(sealed)
    .fetch_one(&mut lab.db)
    .await?;
    assert!(intact);
    Ok(())
}

#[tokio::test]
async fn transfer_waits_for_revoke_and_refuses_closed_path() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let b = lab.accept(true).await?;
    let snap = stage(&mut lab, &command(true), &b, Boundary::Claim).await?;
    let mut other = connect(&lab.socket, &lab.fs, "coordinator").await?;
    let pid: i32 = query_scalar("SELECT pg_backend_pid()")
        .fetch_one(&mut other)
        .await?;
    let mut tx = lab.db.begin().await?;
    query("SELECT fs.revoke_path(1,$1,'test','w2',$2)")
        .bind(&b.rev)
        .bind(sha("deny"))
        .execute(&mut *tx)
        .await?;
    // No sleeps. Commit only after observing the transfer queued behind our lock.
    let commit = async {
        wait_for_blocked(&mut tx, pid).await?;
        tx.commit().await?;
        Ok::<_, anyhow::Error>(())
    };
    let (moved, ()) = tokio::try_join!(transfer_snapshot_epoch(&mut other, 2, &snap), commit)?;
    assert_eq!(moved, 0);
    let unchanged: bool = query_scalar(
        "SELECT NOT fs.path_ok($1) AND bool_and(epoch=1) AND bool_or(state='leased') FROM fs.wrk_job",
    ).bind(&b.rev).fetch_one(&mut lab.db).await?;
    assert!(unchanged);
    Ok(())
}

#[tokio::test]
async fn reconcile_closes_unplanned_build_even_without_queue_retry() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let b = lab.accept(true).await?;
    let c = command(true);
    let (snap, _) = start(
        &mut lab.db,
        &c,
        &b,
        &lab.gate.require(&c, "build")?,
        &reader_spec(&lab.worker)?,
    )
    .await?;
    assert!(!revocation::abort_revoked(&mut lab.db, &b.rev).await?);
    lab.gate.revoke(&Denial("document/17/51".into()))?;
    let entries = lab.gate.entries()?;
    revocation::reconcile(&mut lab.db, &entries).await?;
    revocation::reconcile(&mut lab.db, &entries).await?;
    assert_aborted(&mut lab.db, &snap, "revoked", 2).await
}

#[tokio::test]
async fn queue_denial_before_build_needs_a_confirmed_revocation() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let b = lab.accept(true).await?;
    let snap = stage(&mut lab, &command(true), &b, Boundary::Plan).await?;
    let mut backoff = QueueBackoff::default();
    let now = Instant::now();
    let denied = drain_one_with(
        &mut lab.db,
        &mut backoff,
        &lab.worker,
        1,
        now,
        async |_, _| anyhow::bail!(Error::Denied),
    )
    .await;
    assert_eq!(
        Error::from_anyhow(&denied.unwrap_err()),
        Some(Error::Denied)
    );
    assert!(backoff.is_deferred(&b.rev, now));
    assert!(!register_allowed(&mut lab.db).await?);

    // The path closes between next_skipping and the initial binding lookup.
    backoff.clear(&b.rev);
    let gate = lab.gate.clone();
    let denied = drain_one_with(
        &mut lab.db,
        &mut backoff,
        &lab.worker,
        1,
        now,
        async |db, rev| {
            gate.revoke(&Denial("document/17/51".into()))?;
            query("SELECT fs.revoke_path(1,$1,'test',$2,$3)")
                .bind(rev)
                .bind(gate.barrier()?.1)
                .bind(sha("deny"))
                .execute(&mut *db)
                .await?;
            unidock_pg::binding(db, rev).await?;
            Ok(())
        },
    )
    .await;
    assert_eq!(
        Error::from_anyhow(&denied.unwrap_err()),
        Some(Error::Denied)
    );
    assert!(!backoff.is_deferred(&b.rev, now));
    assert_aborted(&mut lab.db, &snap, "revoked", 2).await
}

#[tokio::test]
async fn reconcile_when_gate_not_ready_keeps_revocations_and_plan_recovers_after_other_revoke()
-> Result<()> {
    let mut lab = Lab::new(false).await?;
    let a = lab.accept(false).await?;
    let b = lab.accept(true).await?;
    let c = command(true);
    let (snap, _) = start(
        &mut lab.db,
        &c,
        &b,
        &lab.gate.require(&c, "build")?,
        &reader_spec(&lab.worker)?,
    )
    .await?;

    // Revoking an unrelated document between start and plan must let build seal on the new epoch.
    lab.gate.revoke(&Denial("document/999/1".into()))?;
    query("SELECT fs.revoke_path(1,$1,'test',$2,$3)")
        .bind(&a.rev)
        .bind(lab.gate.barrier()?.1)
        .bind(sha("deny-other-pre-plan"))
        .execute(&mut lab.db)
        .await?;
    let sealed = Runtime {
        db: &mut lab.db,
        worker: &lab.worker,
        files: &lab.files,
        policy: &lab.gate,
    }
    .build(&c, &b, false)
    .await?;
    assert_eq!(sealed, snap);
    let b_state: String = query_scalar("SELECT state FROM fs.lib_snapshot WHERE snap=$1")
        .bind(&snap)
        .fetch_one(&mut lab.db)
        .await?;
    assert_eq!(b_state, "sealed");

    // With gate.ready = false, reconcile must still persist new revocations instead of rolling back.
    let mut lab2 = Lab::new(false).await?;
    let rev = lab2.accept(true).await?;
    let c2 = command(true);
    let (snap2, _) = start(
        &mut lab2.db,
        &c2,
        &rev,
        &lab2.gate.require(&c2, "build")?,
        &reader_spec(&lab2.worker)?,
    )
    .await?;
    query("UPDATE fs.lib_gate SET ready=false")
        .execute(&mut lab2.db)
        .await?;
    lab2.gate.revoke(&Denial("document/17/51".into()))?;
    let entries = lab2.gate.entries()?;
    revocation::reconcile(&mut lab2.db, &entries).await?;
    let (epoch, path_ok, snap_state): (i64, bool, String) = sqlx::query_as(
        "SELECT g.epoch, fs.path_ok($1), s.state FROM fs.lib_gate g JOIN fs.lib_snapshot s ON s.snap=$2",
    )
    .bind(&rev.rev)
    .bind(&snap2)
    .fetch_one(&mut lab2.db)
    .await?;
    assert_eq!(epoch, 2);
    assert!(!path_ok);
    assert_eq!(snap_state, "building");
    Ok(())
}

#[tokio::test]
async fn exhausted_read_budget_closes_an_existing_build_and_jobs_once() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let b = lab.accept(false).await?;
    let snap = stage(&mut lab, &command(false), &b, Boundary::Claim).await?;
    let spec = reader_spec(&lab.worker)?;
    let mut admin = connect(&lab.socket, &lab.fs, "postgres").await?;
    query("INSERT INTO fs.wrk_read_retry VALUES ($1,4,'22P05','prior',clock_timestamp())")
        .bind(&b.rev)
        .execute(&mut admin)
        .await?;
    for _ in 0..2 {
        assert!(
            !unidock_pg::queue::defer_read(&mut lab.db, &b.rev, "22P05", &spec, "last", 0).await?
        );
    }
    assert_aborted(&mut lab.db, &snap, "document_db_error", 1).await
}
