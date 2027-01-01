mod support;

use anyhow::Result;
use serde_json::Value;
use sqlx::query_scalar;
use support::{Lab, command};
use unidock_cli::reader_spec;
use unidock_core::PolicyGate;
use unidock_pg::{blocks, queue, rebuild};

async fn request(lab: &mut Lab, args: &[&str]) -> Result<Value> {
    let args: Vec<_> = args.iter().map(|s| s.to_string()).collect();
    let spec = reader_spec(&lab.worker)?;
    rebuild::command(&mut lab.db, &lab.gate, &spec, &args).await
}

async fn head(lab: &mut Lab) -> Result<String> {
    Ok(query_scalar("SELECT snap::text FROM lib_head")
        .fetch_one(&mut lab.db)
        .await?)
}

#[tokio::test]
async fn sealed_head_survives_interruption_replay_and_rollback() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let old = lab.build(false, false).await?;
    let args = ["sealed", "rev", old.rev.as_str(), "1"];
    let preview = request(&mut lab, &args).await?;
    assert_eq!(preview["items"][0]["snap"], old.snap);
    assert!(queue::next(&mut lab.db).await?.is_none());
    let token = preview["ticket"].as_str().unwrap();
    let mut apply = args.to_vec();
    apply.extend(["--apply", token]);
    let response = request(&mut lab, &apply).await?;
    assert_eq!(response["queued"], 1);
    lab.reconnect().await?;
    assert_eq!(request(&mut lab, &apply).await?["replay"], true);
    assert_eq!(head(&mut lab).await?, old.snap);
    assert_eq!(queue::next(&mut lab.db).await?.as_ref(), Some(&old.rev));
    let c = command(false);
    let r = lab.accept(false).await?;
    let (staged, _) = blocks::start(
        &mut lab.db,
        &c,
        &r,
        &lab.gate.require(&c, "build")?,
        &reader_spec(&lab.worker)?,
    )
    .await?;
    lab.reconnect().await?;
    queue::recover(&mut lab.db).await?;
    let new = lab.build(false, false).await?;
    assert_ne!(new.snap, old.snap);
    assert_eq!(new.snap, staged);
    assert_eq!(head(&mut lab).await?, new.snap);
    assert_eq!(lab.cell(false, &old).await?["cache"]["lexeme"], "600");
    assert_eq!(request(&mut lab, &apply).await?["replay"], true);
    assert_eq!(
        lab.count("SELECT count(*) FROM wrk_event WHERE kind='head.promoted'")
            .await?,
        2
    );
    assert!(queue::next(&mut lab.db).await?.is_none());
    let rollback = ["rollback", &new.snap, &old.snap];
    request(&mut lab, &rollback).await?;
    assert_eq!(head(&mut lab).await?, old.snap);
    assert_eq!(lab.cell(false, &new).await?["cache"]["lexeme"], "600");
    Ok(())
}

#[tokio::test]
async fn failed_can_be_rebuilt_with_the_same_reader() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let c = command(false);
    let r = lab.accept(false).await?;
    let (old, _) = blocks::start(
        &mut lab.db,
        &c,
        &r,
        &lab.gate.require(&c, "build")?,
        &reader_spec(&lab.worker)?,
    )
    .await?;
    blocks::abort_building_snapshot(&mut lab.db, 1, &old, "reader_failed").await?;
    let preview = request(&mut lab, &["failed", "reason", "reader_failed", "1"]).await?;
    let apply = [
        "failed",
        "reason",
        "reader_failed",
        "1",
        "--apply",
        preview["ticket"].as_str().unwrap(),
    ];
    assert_eq!(request(&mut lab, &apply).await?["queued"], 1);
    let new = lab.build(false, false).await?;
    assert_ne!(new.snap, old);
    assert_eq!(head(&mut lab).await?, new.snap);
    assert_eq!(
        lab.count("SELECT count(*) FROM lib_snapshot WHERE state='failed'")
            .await?,
        1
    );
    assert_eq!(request(&mut lab, &apply).await?["replay"], true);
    Ok(())
}

#[tokio::test]
async fn failed_replacement_does_not_replace_head_or_escape_authority() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let old = lab.build(true, false).await?;
    assert!(
        request(&mut lab, &["sealed", "rev", &old.rev, "101"])
            .await
            .is_err()
    );
    let preview = request(&mut lab, &["sealed", "rev", &old.rev, "1"]).await?;
    let apply = [
        "sealed",
        "rev",
        &old.rev,
        "1",
        "--apply",
        preview["ticket"].as_str().unwrap(),
    ];
    request(&mut lab, &apply).await?;
    let staged: String = query_scalar("SELECT snap::text FROM lib_snapshot WHERE state='building'")
        .fetch_one(&mut lab.db)
        .await?;
    blocks::abort_building_snapshot(&mut lab.db, 1, &staged, "reader_failed").await?;
    assert!(queue::next(&mut lab.db).await?.is_none());
    assert_eq!(head(&mut lab).await?, old.snap);
    assert_eq!(lab.cell(true, &old).await?["cache"]["lexeme"], "600");
    // Replaying the same ticket must not retry a failed replacement, but an
    // operator can explicitly approve a new preview of that same old head.
    assert_eq!(request(&mut lab, &apply).await?["replay"], true);
    assert!(queue::next(&mut lab.db).await?.is_none());
    let retry = request(&mut lab, &["sealed", "rev", &old.rev, "1"]).await?;
    assert_ne!(retry["ticket"], preview["ticket"]);
    lab.revoke().await?;
    assert!(request(&mut lab, &apply).await.is_err());
    assert!(lab.cell(true, &old).await.is_err());
    Ok(())
}

#[tokio::test]
async fn target_reader_is_pinned_and_invalidated_previews_do_not_mutate() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let old = lab.build(false, false).await?;
    let spec = reader_spec(&lab.worker)?;
    let mut next = spec.clone();
    next["lab_revision"] = serde_json::json!(2);
    sqlx::query("INSERT INTO lib_handler VALUES($1,'next','2','reader',$2,'enabled')")
        .bind(unidock_model::digest(&next))
        .bind(&next)
        .execute(&mut lab.db)
        .await?;
    let old_sha = unidock_model::hash_json(&spec)?;
    let mut args = vec![
        "sealed".to_string(),
        "reader".to_string(),
        old_sha,
        "1".to_string(),
    ];
    let preview = rebuild::command(&mut lab.db, &lab.gate, &next, &args).await?;
    assert_eq!(preview["items"][0]["snap"], old.snap);
    args.extend(["--apply".into(), preview["ticket"].as_str().unwrap().into()]);
    assert!(
        rebuild::command(&mut lab.db, &lab.gate, &spec, &args)
            .await
            .is_err()
    );
    assert_eq!(lab.count("SELECT count(*) FROM wrk_rebuild").await?, 0);
    rebuild::command(&mut lab.db, &lab.gate, &next, &args).await?;
    let c = command(false);
    let r = lab.accept(false).await?;
    let p = lab.gate.require(&c, "build")?;
    assert!(blocks::start(&mut lab.db, &c, &r, &p, &spec).await.is_err());
    let (snap, _) = blocks::start(&mut lab.db, &c, &r, &p, &next).await?;
    assert_ne!(snap, old.snap);
    assert_eq!(head(&mut lab).await?, old.snap);
    assert_eq!(
        lab.count("SELECT count(*) FROM lib_audit WHERE action='rebuild'")
            .await?,
        1
    );
    Ok(())
}
