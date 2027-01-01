mod support;

use anyhow::Result;
use sqlx::{query, query_scalar};
use std::time::Instant;
use support::Lab;
use unidock_cli::queue_guard::{QueueBackoff, drain_one_with, sqlstate_tag, sqlx_error};
use unidock_pg::{connect, queue};

#[tokio::test]
async fn document_errors_survive_restart_and_close_without_a_build() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let rev = lab.accept(false).await?.rev;
    let mut admin = connect(&lab.socket, &lab.fs, "postgres").await?;
    for attempt in 1..=5 {
        let error = drain_one_with(
            &mut lab.db,
            &mut QueueBackoff::default(),
            &lab.worker,
            1,
            Instant::now(),
            async |db, _| {
                query(r#"SELECT '{"x":"\u0000"}'::jsonb"#)
                    .execute(db)
                    .await?;
                Ok(())
            },
        )
        .await
        .unwrap_err();
        assert_eq!(sqlstate_tag(sqlx_error(&error).unwrap()), "22P05");
        lab.reconnect().await?;
        assert_eq!(queue::next(&mut lab.db).await?, None);
        assert_eq!(
            queue::next_skipping(&mut lab.db, &["other".into()]).await?,
            None
        );
        let count: i32 =
            query_scalar("SELECT attempts FROM fs.wrk_read_retry WHERE rev=$1 AND reason='22P05'")
                .bind(&rev)
                .fetch_one(&mut lab.db)
                .await?;
        assert_eq!(count, attempt);
        if attempt < 5 {
            query("UPDATE fs.wrk_read_retry SET due_at=clock_timestamp() WHERE rev=$1")
                .bind(&rev)
                .execute(&mut admin)
                .await?;
            assert_eq!(queue::next(&mut lab.db).await?.as_ref(), Some(&rev));
        }
    }
    assert_eq!(
        lab.count(
            "SELECT count(*) FROM lib_snapshot WHERE state='failed' AND reason='document_db_error'"
        )
        .await?,
        1
    );
    assert_eq!(
        lab.count("SELECT count(*) FROM lib_audit WHERE action='abort_building_snapshot'")
            .await?,
        1
    );
    assert_eq!(lab.count("SELECT count(*) FROM pending_read").await?, 0);
    Ok(())
}

#[tokio::test]
async fn resource_exhaustion_does_not_consume_a_document_attempt() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let rev = lab.accept(false).await?.rev;
    let mut backoff = QueueBackoff::default();
    let error = drain_one_with(
        &mut lab.db,
        &mut backoff,
        &lab.worker,
        1,
        Instant::now(),
        async |db, _| {
            query("DO $$ BEGIN RAISE SQLSTATE '53100'; END $$")
                .execute(db)
                .await?;
            Ok(())
        },
    )
    .await
    .unwrap_err();
    assert_eq!(sqlstate_tag(sqlx_error(&error).unwrap()), "53100");
    assert_eq!(backoff.active_count(Instant::now()), 0);
    lab.reconnect().await?;
    assert_eq!(queue::next(&mut lab.db).await?, Some(rev));
    assert_eq!(
        lab.count("SELECT count(*) FROM fs.wrk_read_retry").await?,
        0
    );
    lab.build(false, false).await?;
    Ok(())
}
