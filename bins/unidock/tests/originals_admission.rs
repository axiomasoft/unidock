mod support;

use anyhow::Result;
use sqlx::{query, query_scalar};
use std::fs;
use support::*;
use unidock_cli::replica;

#[tokio::test]
async fn one_pass_detects_all_missing_files_and_rejects_an_unbound_volume() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    lab.accept(false).await?;
    let name: String = query_scalar("SELECT object_id::text FROM fs.lib_replica")
        .fetch_one(&mut lab.db)
        .await?;
    let root = lab.files.root.clone();
    fs::remove_file(root.join(name))?;
    let mut admin = unidock_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    query("INSERT INTO fs.lib_replica SELECT store, 'second', ver, sha, kind, verified_at, retain_to, state FROM fs.lib_replica")
        .execute(&mut admin).await?;
    let count = "SELECT count(*) FROM fs.lib_replica WHERE state='lost'";
    fs::write(root.join("space"), "foreign")?;
    assert!(replica::verify(&mut lab.db, &root, false).await.is_err());
    assert_eq!(lab.count(count).await?, 0);
    fs::write(root.join("space"), &lab.space)?;
    assert!(replica::verify(&mut lab.db, &root, false).await.is_err());
    assert_eq!(lab.count(count).await?, 2);
    Ok(())
}

#[tokio::test]
async fn status_uses_only_the_bound_original_and_refuses_a_foreign_volume() -> Result<()> {
    use unidock_core::{Catalog, PolicyGate};
    use unidock_pg::{Cut, Ingress, connect};

    let mut lab = Lab::new(false).await?;
    let c = command(false);
    lab.accept(false).await?;
    let name: String = query_scalar("SELECT object_id::text FROM fs.lib_replica")
        .fetch_one(&mut lab.db)
        .await?;
    let root = lab.files.root.clone();
    let mut admin = connect(&lab.socket, &lab.fs, "postgres").await?;
    sqlx::raw_sql(
        "INSERT INTO fs.lib_blob(sha,bytes) VALUES(sha256('other'),5);
         INSERT INTO fs.lib_replica VALUES('disk','other','1',sha256('other'),'managed',now(),'infinity','held')"
    ).execute(&mut admin).await?;
    let mut db = Ingress {
        source: "lab".into(),
        coordinator: connect(&lab.socket, &lab.fs, "coordinator").await?,
        ingress: connect(&lab.socket, &lab.fs, "ingress").await?,
        cut: Cut::None,
    };
    let mut catalog = replica::CheckedIngress {
        inner: &mut db,
        root: &root,
    };
    let permit = || lab.gate.require(&c, "status");
    fs::write(root.join("space"), &lab.space)?;
    assert!(catalog.status(permit()?, &c).await?.unwrap().replica_alive);
    let count = "SELECT count(*) FROM fs.lib_replica WHERE state='lost'";
    assert_eq!(
        query_scalar::<_, i64>(count).fetch_one(&mut lab.db).await?,
        0
    );
    fs::remove_file(root.join(name))?;
    fs::write(root.join("space"), "foreign")?;
    assert!(catalog.status(permit()?, &c).await.is_err());
    assert_eq!(
        query_scalar::<_, i64>(count).fetch_one(&mut lab.db).await?,
        0
    );
    fs::write(root.join("space"), &lab.space)?;
    assert!(!catalog.status(permit()?, &c).await?.unwrap().replica_alive);
    assert_eq!(
        query_scalar::<_, i64>(count).fetch_one(&mut lab.db).await?,
        1
    );
    Ok(())
}

#[tokio::test]
async fn scan_age_is_unknown_until_a_complete_pass_and_retained_on_failure() -> Result<()> {
    let lab = Lab::new(false).await?;
    let path = lab.tmp.path().join(replica::SCAN_FILE);
    let mut report = replica::ScanReport::load(&path);
    assert!(report.metrics()["age_s"].is_null());
    report.record(
        &path,
        Some(replica::Scan {
            checked: 5,
            missing: 1,
        }),
    );
    report.record(&path, None);
    let latest = replica::ScanReport::load(&path).metrics();
    assert!(latest["age_s"].is_u64());
    assert_eq!(latest["checked"], 5);
    assert_eq!(latest["missing"], 1);
    assert_eq!(latest["last_attempt_ok"], false);
    Ok(())
}

#[tokio::test]
async fn shutdown_between_pages_does_not_publish_a_partial_scan() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    lab.accept(false).await?;
    let root = &lab.files.root;
    fs::write(root.join("space"), &lab.space)?;
    let name: String = query_scalar("SELECT object_id::text FROM fs.lib_replica")
        .fetch_one(&mut lab.db)
        .await?;
    let mut admin = unidock_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    query(
        "INSERT INTO fs.lib_replica SELECT store, 'zz-' || lpad(i::text,3,'0'), ver, sha, kind,
             verified_at, retain_to, state FROM fs.lib_replica CROSS JOIN generate_series(1,512) i",
    )
    .execute(&mut admin)
    .await?;
    for i in 1..512 {
        fs::hard_link(root.join(&name), root.join(format!("zz-{i:03}")))?;
    }

    let path = lab.tmp.path().join(replica::SCAN_FILE);
    let mut report = replica::ScanReport::default();
    report.record(
        &path,
        Some(replica::Scan {
            checked: 1,
            missing: 0,
        }),
    );
    let previous = fs::read(&path)?;
    let mut pages = 0;
    let completed = report
        .run(&mut lab.db, root, &path, || {
            pages += 1;
            pages > 1
        })
        .await?;
    assert!(!completed);
    assert_eq!(pages, 2);
    assert_eq!(fs::read(&path)?, previous);
    assert_eq!(report.metrics()["checked"], 1);
    let lost = "SELECT count(*) FROM fs.lib_replica WHERE state='lost'";
    assert_eq!(
        query_scalar::<_, i64>(lost).fetch_one(&mut lab.db).await?,
        0
    );
    assert!(report.run(&mut lab.db, root, &path, || false).await?);
    assert_eq!(report.metrics()["checked"], 513);
    assert_eq!(report.metrics()["missing"], 1);
    Ok(())
}

fn loops_on(plan: &serde_json::Value, relation: &str) -> i64 {
    let own = if plan["Relation Name"] == relation {
        plan["Actual Loops"].as_i64().unwrap_or_default()
    } else {
        0
    };
    own + plan["Plans"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|child| loops_on(child, relation))
        .sum::<i64>()
}

#[tokio::test]
async fn empty_queue_does_not_visit_completed_acquisitions() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    lab.build(false, false).await?;
    assert_idle_queue(&mut lab).await
}

async fn assert_idle_queue(lab: &mut Lab) -> Result<()> {
    let mut scans = Vec::new();
    for source in ["", "lab", "unrelated"] {
        query("SELECT set_config('unidock.tenant',$1,false)")
            .bind(source)
            .execute(&mut lab.db)
            .await?;
        assert_eq!(lab.count("SELECT count(*) FROM pending_read").await?, 0);
        let plan: serde_json::Value = query_scalar(
            "EXPLAIN (ANALYZE, FORMAT JSON) SELECT count(*)::bigint FROM pending_read",
        )
        .fetch_one(&mut lab.db)
        .await?;
        scans.push(loops_on(&plan[0]["Plan"], "lib_acquisition"));
    }
    query("RESET unidock.tenant").execute(&mut lab.db).await?;
    assert_eq!(scans, [0, 0, 0], "global, visible tenant, unrelated tenant");
    let mut admin = unidock_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    assert_eq!(
        query_scalar::<_, i64>("SELECT count(*) FROM fs.wrk_first_read")
            .fetch_one(&mut admin)
            .await?,
        0
    );
    Ok(())
}

async fn mirror_receipt(db: &mut sqlx::PgConnection, rev: &str) -> Result<()> {
    let inserted = query(
        "INSERT INTO lib_acquisition SELECT 'other','mirror',request_sha,rev,retain_to,
        received_at-interval '1 day',source_proof FROM lib_acquisition WHERE rev=$1",
    )
    .bind(rev)
    .execute(db)
    .await?;
    assert_eq!(inserted.rows_affected(), 1);
    Ok(())
}

#[tokio::test]
async fn queue_filters_by_source_and_rechecks_revocations() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let first = lab.accept(false).await?;
    let mut admin = unidock_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    mirror_receipt(&mut admin, &first.rev).await?;
    assert_eq!(lab.count("SELECT count(*) FROM pending_read").await?, 1);
    for source in ["unrelated", "other", "lab"] {
        query("SELECT set_config('unidock.tenant',$1,false)")
            .bind(source)
            .execute(&mut lab.db)
            .await?;
        let n = lab
            .count(
                "SELECT count(*) FROM pending_read p JOIN lib_acquisition a ON
                    (p.rev,p.received_at)=(a.rev,a.received_at)",
            )
            .await?;
        assert_eq!(n, i64::from(source != "unrelated"));
    }
    lab.build(false, false).await?;
    query("RESET unidock.tenant").execute(&mut lab.db).await?;
    assert_eq!(lab.count("SELECT count(*) FROM pending_read").await?, 0);
    lab.accept(true).await?;
    assert_eq!(lab.count("SELECT count(*) FROM pending_read").await?, 1);
    lab.revoke().await?;
    assert_eq!(lab.count("SELECT count(*) FROM pending_read").await?, 0);
    Ok(())
}

#[tokio::test]
async fn queue_late_receipt_for_a_sealed_revision_never_requeues_it() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let old = lab.build(false, false).await?;
    let mut other = command(false);
    other.delivery_key = "alternate".into();
    let result = lab.deliver(&other, unidock_pg::Cut::None, false).await?;
    assert_eq!(result["data"]["rev"], old.rev);
    assert_eq!(lab.count("SELECT count(*) FROM lib_acquisition").await?, 2);
    assert!(unidock_pg::queue::next(&mut lab.db).await?.is_none());
    assert_idle_queue(&mut lab).await
}

#[tokio::test]
async fn queue_rebuild_requires_a_visible_source_and_keeps_its_own_time() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let old = lab.build(false, false).await?;
    let spec = unidock_cli::reader_spec(&lab.worker)?;
    let mut args = vec![
        "sealed".to_owned(),
        "rev".into(),
        old.rev.clone(),
        "1".into(),
    ];
    let plan = unidock_pg::rebuild::command(&mut lab.db, &lab.gate, &spec, &args).await?;
    args.extend(["--apply".into(), plan["ticket"].as_str().unwrap().into()]);
    let applied = unidock_pg::rebuild::command(&mut lab.db, &lab.gate, &spec, &args).await?;
    assert_eq!(applied["queued"], 1);
    for source in ["unrelated", "lab"] {
        query("SELECT set_config('unidock.tenant',$1,false)")
            .bind(source)
            .execute(&mut lab.db)
            .await?;
        let n = lab.count("SELECT count(*) FROM pending_read").await?;
        assert_eq!(n, i64::from(source == "lab"));
        assert_eq!(
            unidock_pg::queue::next(&mut lab.db).await?.as_ref(),
            (source == "lab").then_some(&old.rev)
        );
    }
    assert_eq!(
        lab.count(
            "SELECT count(*) FROM pending_read p JOIN lib_snapshot s ON
            (p.rev,p.received_at)=(s.rev,s.created_at) WHERE s.state='building'"
        )
        .await?,
        1
    );
    query("RESET unidock.tenant").execute(&mut lab.db).await?;
    assert_ne!(lab.build(false, false).await?.snap, old.snap);
    assert_idle_queue(&mut lab).await
}

#[tokio::test]
async fn queue_concurrent_receipt_cannot_leave_a_failed_revision_pending() -> Result<()> {
    use sqlx::Connection;
    use unidock_core::PolicyGate;

    let mut lab = Lab::new(false).await?;
    let accepted = lab.accept(false).await?;
    let c = command(false);
    let (snap, _) = unidock_pg::blocks::start(
        &mut lab.db,
        &c,
        &accepted,
        &lab.gate.require(&c, "build")?,
        &unidock_cli::reader_spec(&lab.worker)?,
    )
    .await?;
    let mut admin = unidock_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    let pid: i32 = query_scalar("SELECT pg_backend_pid()")
        .fetch_one(&mut admin)
        .await?;
    let mut tx = lab.db.begin().await?;
    query("UPDATE lib_snapshot SET state='failed', reason='reader' WHERE snap=$1")
        .bind(&snap)
        .execute(&mut *tx)
        .await?;
    // The second receipt sees a building snapshot until the other transaction commits.
    let insert = mirror_receipt(&mut admin, &accepted.rev);
    tokio::pin!(insert);
    let completed = tokio::select! {
        result = &mut insert => { result?; true },
        result = wait_for_lock(&mut tx, pid) => { result?; false },
    };
    tx.commit().await?;
    if !completed {
        insert.await?;
    }
    assert_eq!(lab.count("SELECT count(*) FROM lib_acquisition").await?, 2);
    assert_idle_queue(&mut lab).await
}

async fn wait_for_lock(db: &mut sqlx::PgConnection, pid: i32) -> Result<()> {
    let until = std::time::Instant::now() + std::time::Duration::from_secs(5);
    while !query_scalar::<_, bool>("SELECT pg_backend_pid()=ANY(pg_blocking_pids($1))")
        .bind(pid)
        .fetch_one(&mut *db)
        .await?
    {
        anyhow::ensure!(std::time::Instant::now() < until, "lock not observed");
        tokio::task::yield_now().await;
    }
    Ok(())
}

#[tokio::test]
async fn queue_first_read_markers_are_scoped_read_only_and_transactional() -> Result<()> {
    use sqlx::Connection;

    let mut lab = Lab::new(false).await?;
    let first = lab.accept(false).await?;
    let mut admin = unidock_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    let mut ingress = unidock_pg::connect(&lab.socket, &lab.fs, "ingress").await?;
    let markers = "SELECT count(*) FROM fs.wrk_first_read";
    assert_eq!(lab.count(markers).await?, 1);
    assert!(query(markers).execute(&mut ingress).await.is_err());
    for operation in ["INSERT", "UPDATE", "DELETE", "TRUNCATE"] {
        let granted: bool = query_scalar("SELECT has_table_privilege('fs.wrk_first_read',$1)")
            .bind(operation)
            .fetch_one(&mut lab.db)
            .await?;
        assert!(!granted);
    }
    query("SET unidock.tenant='other'")
        .execute(&mut lab.db)
        .await?;
    assert_eq!(lab.count(markers).await?, 0);
    let mut tx = admin.begin().await?;
    mirror_receipt(&mut tx, &first.rev).await?;
    assert_eq!(lab.count(markers).await?, 0);
    tx.commit().await?;
    assert_eq!(lab.count(markers).await?, 1);
    query("RESET unidock.tenant").execute(&mut lab.db).await?;
    assert_eq!(lab.count(markers).await?, 1);
    lab.build(false, false).await?;
    assert_eq!(lab.count(markers).await?, 0);
    lab.accept(true).await?;
    assert_eq!(lab.count(markers).await?, 1);
    lab.revoke().await?;
    assert_eq!(lab.count(markers).await?, 0);
    assert_eq!(
        query_scalar::<_, i64>(markers)
            .fetch_one(&mut admin)
            .await?,
        0
    );
    Ok(())
}

#[tokio::test]
async fn queue_rejects_receipts_using_a_stale_transaction_snapshot() -> Result<()> {
    use sqlx::Connection;

    let mut lab = Lab::new(false).await?;
    let first = lab.accept(false).await?;
    let mut admin = unidock_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    let mut tx = admin.begin().await?;
    query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        .execute(&mut *tx)
        .await?;
    query("SELECT * FROM pending_read")
        .execute(&mut *tx)
        .await?;
    lab.build(false, false).await?;
    let err = mirror_receipt(&mut tx, &first.rev).await.unwrap_err();
    assert!(
        err.to_string()
            .contains("first read requires read committed")
    );
    tx.rollback().await?;
    assert_eq!(lab.count("SELECT count(*) FROM lib_acquisition").await?, 1);
    assert_idle_queue(&mut lab).await
}

#[tokio::test]
async fn queue_migration_requires_a_fresh_unscoped_snapshot_before_ddl() -> Result<()> {
    use sqlx::Connection;

    let lab = Lab::new(false).await?;
    let mut admin = unidock_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    let isolation = "first read backfill requires read committed";
    for (setting, expected) in [
        ("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ", isolation),
        ("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE", isolation),
        (
            "SET LOCAL unidock.tenant='lab'",
            "unscoped migration required",
        ),
    ] {
        let mut tx = admin.begin().await?;
        query(setting).execute(&mut *tx).await?;
        query("SET LOCAL ROLE fs_owner").execute(&mut *tx).await?;
        // Execute the actual migration. Its preconditions must precede even
        // the CREATE TABLE that would fail on this already migrated fixture.
        let error = sqlx::raw_sql(include_str!(
            "../../../migrations/pg19/024_pending_read.sql"
        ))
        .execute(&mut *tx)
        .await
        .unwrap_err();
        assert_eq!(error.as_database_error().unwrap().message(), expected);
        tx.rollback().await?;
    }
    Ok(())
}

#[tokio::test]
async fn queue_allows_postgres_read_uncommitted_receipts() -> Result<()> {
    use sqlx::Connection;

    let mut lab = Lab::new(false).await?;
    let first = lab.accept(false).await?;
    let mut admin = unidock_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    let mut tx = admin.begin().await?;
    query("SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED")
        .execute(&mut *tx)
        .await?;
    mirror_receipt(&mut tx, &first.rev).await?;
    tx.commit().await?;
    assert_eq!(lab.count("SELECT count(*) FROM lib_acquisition").await?, 2);
    assert_eq!(lab.count("SELECT count(*) FROM pending_read").await?, 1);
    Ok(())
}
