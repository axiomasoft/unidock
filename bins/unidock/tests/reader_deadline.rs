mod support;

use anyhow::Result;
use std::time::{Duration, Instant};
use support::{Lab, packet, synthetic, synthetic_command};
use unidock_cli::{
    Runtime,
    queue_guard::{QueueBackoff, drain_one_with},
};
use unidock_model::Accepted;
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

#[tokio::test]
async fn only_committed_progress_earns_a_fresh_attempt() -> Result<()> {
    use serde_json::json;
    use unidock_core::PolicyGate;
    use unidock_pg::blocks::{claim, plan, put, start};
    let mut lab = Lab::new(false).await?;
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
