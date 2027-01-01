mod support;

use anyhow::Result;
use serde_json::json;
use std::time::{Duration, Instant};
use support::{Lab, packet, synthetic, synthetic_command};
use unidock_cli::{
    Runtime,
    queue_guard::{QueueBackoff, drain_one_with},
};
use unidock_core::PolicyGate;
use unidock_model::{Accepted, Error};
use unidock_pg::blocks::{claim, plan, put, start};
use unidock_pg::{Cut, connect};

#[tokio::test]
async fn delayed_commits_dont_exhaust_the_reader() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let rows = (1..=2400)
        .map(|i| format!(r#"<row r="{i}"><c r="A{i}"><v>{i}</v></c></row>"#))
        .collect::<String>();
    let bytes = synthetic(&format!("<sheetData>{rows}</sheetData>"))?;
    let cmd = synthetic_command(&bytes);
    let response = lab
        .exchange(packet(&cmd, false), Some(bytes), Cut::None, false)
        .await?;
    let accepted: Accepted = serde_json::from_value(response["data"].clone())?;
    // The trigger sleeps only on the first 16 distinct blocks. Each statement
    // remains well inside the database timeout and the permit lifetime.
    let mut admin = connect(&lab.socket, &lab.fs, "postgres").await?;
    sqlx::raw_sql(
        "CREATE FUNCTION fs.slow_commit() RETURNS trigger LANGUAGE plpgsql AS $$
         BEGIN PERFORM pg_sleep(2); RETURN NEW; END $$;
         CREATE TRIGGER slow AFTER INSERT ON fs.lib_block FOR EACH ROW
         WHEN (new.n < 16) EXECUTE FUNCTION fs.slow_commit()",
    )
    .execute(&mut admin)
    .await?;
    let start = Instant::now();
    let mut backoff = QueueBackoff::default();
    let result = drain_one_with(
        &mut lab.db,
        &mut backoff,
        &lab.worker,
        1,
        start,
        async |db, _| {
            Runtime {
                db,
                files: &lab.files,
                worker: &lab.worker,
                policy: &lab.gate,
            }
            .build(&cmd, &accepted, false)
            .await?;
            Ok(())
        },
    )
    .await;
    assert!(start.elapsed() >= Duration::from_secs(30));
    assert_eq!(
        lab.count("SELECT count(*) FROM lib_snapshot WHERE state='failed'")
            .await?,
        0
    );
    assert!(result?);
    assert_eq!(
        lab.count("SELECT count(*) FROM lib_snapshot WHERE state='sealed'")
            .await?,
        1
    );
    assert_eq!(lab.count("SELECT count(*) FROM wrk_read_retry").await?, 0);
    Ok(())
}

async fn building(lab: &mut Lab) -> Result<String> {
    let bytes = synthetic(r#"<sheetData><row r="1"/></sheetData>"#)?;
    let cmd = synthetic_command(&bytes);
    let response = lab
        .exchange(packet(&cmd, false), Some(bytes), Cut::None, false)
        .await?;
    let accepted: Accepted = serde_json::from_value(response["data"].clone())?;
    let (snap, _) = start(
        &mut lab.db,
        &cmd,
        &accepted,
        &lab.gate.require(&cmd, "build")?,
        &lab.worker.ready()?,
    )
    .await?;
    plan(&mut lab.db, &snap, &[json!({"part":"sheet1"})], 1).await?;
    Ok(snap)
}

async fn write_first(db: &mut sqlx::PgConnection, snap: &str) -> Result<()> {
    let lease = claim(db, 1, &format!("{snap}-sheet1")).await?;
    put(
        db,
        &lease,
        0,
        &json!({"row":1,"cells":{}}),
        &json!({"row":1}),
        Cut::None,
    )
    .await?;
    Ok(())
}

#[tokio::test]
async fn only_committed_progress_earns_a_fresh_attempt() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let snap = building(&mut lab).await?;
    let mut attempts = 0;
    let mut backoff = QueueBackoff::default();
    let first = drain_one_with(
        &mut lab.db,
        &mut backoff,
        &lab.worker,
        3,
        Instant::now(),
        async |db, _| {
            attempts += 1;
            write_first(db, &snap).await?;
            anyhow::bail!("reader interrupted after commit")
        },
    )
    .await;
    assert_eq!(attempts, 1);
    assert_eq!(lab.count("SELECT count(*) FROM lib_block").await?, 1);
    assert_eq!(
        lab.count("SELECT count(*) FROM lib_snapshot WHERE state='building'")
            .await?,
        1
    );
    assert!(first?);
    assert_eq!(lab.count("SELECT count(*) FROM wrk_read_retry").await?, 0);
    // A replay of the same block is not progress.
    let second = drain_one_with(
        &mut lab.db,
        &mut QueueBackoff::default(),
        &lab.worker,
        1,
        Instant::now(),
        async |db, _| {
            write_first(db, &snap).await?;
            anyhow::bail!("reader interrupted without progress")
        },
    )
    .await;
    assert!(second.is_err());
    assert_eq!(
        lab.count(
            "SELECT count(*) FROM lib_snapshot WHERE state='failed' AND reason='reader_failed'"
        )
        .await?,
        1
    );
    Ok(())
}

#[tokio::test]
async fn progress_survives_disconnect_before_failure_recording() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let snap = building(&mut lab).await?;
    let mut admin = connect(&lab.socket, &lab.fs, "postgres").await?;
    let pid: i32 = sqlx::query_scalar("SELECT pg_backend_pid()")
        .fetch_one(&mut lab.db)
        .await?;
    let mut backoff = QueueBackoff::default();
    let err = drain_one_with(
        &mut lab.db,
        &mut backoff,
        &lab.worker,
        1,
        Instant::now(),
        async |db, _| {
            write_first(db, &snap).await?;
            sqlx::query("SELECT pg_terminate_backend($1, 2000)")
                .bind(pid)
                .execute(&mut admin)
                .await?;
            anyhow::bail!(Error::ReaderFailed)
        },
    )
    .await
    .unwrap_err();
    assert!(err.to_string().contains("reader_failed persist="));
    lab.reconnect().await?;
    assert!(
        drain_one_with(
            &mut lab.db,
            &mut backoff,
            &lab.worker,
            1,
            Instant::now(),
            async |_, _| panic!("retry before yielding")
        )
        .await?
    );
    assert_eq!(
        lab.count("SELECT count(*) FROM lib_snapshot WHERE state='building'")
            .await?,
        1
    );
    assert_eq!(lab.count("SELECT count(*) FROM wrk_read_retry").await?, 0);
    Ok(())
}

#[tokio::test]
async fn integrity_fault_takes_precedence_over_progress() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let snap = building(&mut lab).await?;
    let err = drain_one_with(
        &mut lab.db,
        &mut QueueBackoff::default(),
        &lab.worker,
        3,
        Instant::now(),
        async |db, _| {
            write_first(db, &snap).await?;
            anyhow::bail!(Error::Corrupt)
        },
    )
    .await
    .unwrap_err();
    assert_eq!(Error::from_anyhow(&err), Some(Error::Incomplete));
    assert_eq!(
        lab.count("SELECT count(*) FROM lib_snapshot WHERE state='failed' AND reason='Corrupt'")
            .await?,
        1
    );
    Ok(())
}

#[tokio::test]
async fn exhausted_wait_only_defers_when_no_progress() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let snap = building(&mut lab).await?;
    let mut backoff = QueueBackoff::default();
    for progress in [false, true] {
        let result = drain_one_with(
            &mut lab.db,
            &mut backoff,
            &lab.worker,
            1,
            Instant::now() + Duration::from_secs(10),
            async |db, _| {
                if progress {
                    write_first(db, &snap).await?;
                }
                anyhow::bail!(Error::Overloaded)
            },
        )
        .await;
        if progress {
            assert!(result?);
        } else {
            assert_eq!(
                Error::from_anyhow(&result.unwrap_err()),
                Some(Error::Overloaded)
            );
        }
        assert_eq!(backoff.active_count(Instant::now()), 1);
        assert_eq!(
            backoff.active_count(Instant::now() + Duration::from_secs(6)),
            0
        );
        assert_eq!(lab.count("SELECT count(*) FROM wrk_read_retry").await?, 0);
    }
    Ok(())
}
