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
    assert_eq!(lab.count("SELECT count(*) FROM pending_read").await?, 0);
    let plan: serde_json::Value =
        query_scalar("EXPLAIN (ANALYZE, FORMAT JSON) SELECT count(*)::bigint FROM pending_read")
            .fetch_one(&mut lab.db)
            .await?;
    assert_eq!(loops_on(&plan[0]["Plan"], "lib_acquisition"), 0);
    Ok(())
}

#[tokio::test]
async fn queue_filters_by_source_and_rechecks_revocations() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let first = lab.accept(false).await?;
    let mut admin = unidock_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    query(
        "INSERT INTO lib_acquisition SELECT 'other','mirror',request_sha,rev,retain_to,
        received_at-interval '1 day',source_proof FROM lib_acquisition WHERE rev=$1",
    )
    .bind(&first.rev)
    .execute(&mut admin)
    .await?;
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
