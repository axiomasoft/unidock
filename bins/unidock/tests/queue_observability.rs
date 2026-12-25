mod support;

use anyhow::Result;
use sqlx::{query, query_scalar};
use support::*;
use unidock_core::hardening::{LoadShedder, Pressure, Priority};
use unidock_model::{Error, sha};
use unidock_pg::queue::{observability, reap_expired};

#[tokio::test]
async fn e12_reap_expired_leases_and_observability_metrics() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let t = lab.task(false).await?;
    let base = t.base.clone();

    // Check observability/1 shape before mutations.
    let before = observability(&mut lab.db).await?;
    assert_eq!(before["schema"], "observability/1");
    assert!(before["goodput_snapshots"].as_i64().unwrap() >= 1);
    assert_eq!(before["expired_leases"].as_i64().unwrap(), 0);

    // Expire the leased job (with no armed attempt) -> reap_expired MUST reclaim it to 'ready'.
    let job_id = &t.job;
    query(
        "UPDATE fs.wrk_job SET state = 'leased', worker = 'dead-worker',
         expires = clock_timestamp() - interval '10 seconds' WHERE job = $1",
    )
    .bind(job_id)
    .execute(&mut lab.db)
    .await?;

    let mid = observability(&mut lab.db).await?;
    assert_eq!(mid["expired_leases"].as_i64().unwrap(), 1);

    let reaped = reap_expired(&mut lab.db, &sha(b"reap-test-1")).await?;
    assert_eq!(reaped, 1);

    let state_after: String = query_scalar("SELECT state FROM fs.wrk_job WHERE job = $1")
        .bind(job_id)
        .fetch_one(&mut lab.db)
        .await?;
    assert_eq!(state_after, "ready");

    // Original direct snapshot remains readable.
    assert_eq!(lab.cell(false, &base).await?["cache"]["lexeme"], "600");

    // Second isolated lab: lease and arm an attempt -> reap_expired MUST NOT reclaim it (D07).
    let mut lab2 = Lab::new(false).await?;
    let t2 = lab2.task(true).await?;
    t2.reserve(&mut lab2.db, &lab2.gate, 60000).await?;
    t2.arm(&mut lab2.db, &lab2.gate).await?;
    query(
        "UPDATE fs.wrk_job SET state = 'leased', worker = 'dead-worker-2',
         expires = clock_timestamp() - interval '10 seconds' WHERE job = $1",
    )
    .bind(&t2.job)
    .execute(&mut lab2.db)
    .await?;
    let reaped_armed = reap_expired(&mut lab2.db, &sha(b"reap-test-2")).await?;
    assert_eq!(reaped_armed, 0);
    let armed_state: String = query_scalar("SELECT state FROM fs.wrk_job WHERE job = $1")
        .bind(&t2.job)
        .fetch_one(&mut lab2.db)
        .await?;
    assert_eq!(armed_state, "leased");

    let after = observability(&mut lab2.db).await?;
    assert_eq!(after["expired_leases"].as_i64().unwrap(), 1);
    assert!(after["attempts_total"].as_i64().unwrap() >= 1);
    assert!(after["consumer_lag_max"].as_i64().unwrap() >= 0);

    // LoadShedder always admits P0 even under saturated pressure.
    let mut shedder = LoadShedder::new();
    let crit = Pressure::new(0.98, 0.96, 0.99);
    assert!(shedder.admit(Priority::P0, crit).is_ok());
    assert_eq!(shedder.admit(Priority::P3, crit), Err(Error::Limit));
    assert_eq!(shedder.admit(Priority::P2, crit), Err(Error::Limit));
    assert_eq!(shedder.admit(Priority::P1, crit), Err(Error::Limit));
    Ok(())
}

#[tokio::test]
async fn load_shedder_protects_p0_and_status_under_host_admission() -> Result<()> {
    use std::os::unix::net::UnixStream;
    use unidock_core::hardening::SharedShedder;
    use unidock_io::host;

    let mut lab = Lab::new(false).await?;
    let shedder = SharedShedder::new();
    let high = Pressure::new(0.85, 0.1, 0.1);
    let cmd = command(false);
    let payload = book()?;

    // Under high pressure (0.85), host.ingest (P2) is shed with Limit and retry=none.
    let (server_sock, mut client_sock) = UnixStream::pair()?;
    let mut catalog = unidock_pg::Ingress {
        source: "lab".into(),
        coordinator: unidock_pg::connect(&lab.socket, &lab.fs, "coordinator").await?,
        ingress: unidock_pg::connect(&lab.socket, &lab.fs, "ingress").await?,
        cut: unidock_pg::Cut::None,
    };
    let gate = lab.gate.clone();
    let files = lab.files.clone();
    let worker = lab.worker.clone();
    let shedder_ref = &shedder;
    let uid = unsafe { libc::getuid() };
    let client = std::thread::spawn(move || -> Result<serde_json::Value> {
        host::handshake(&mut client_sock)?;
        host::send(&mut client_sock, 1, &host::packet(&cmd, false))?;
        let raw = host::frame(&mut client_sock, 4)?;
        Ok(serde_json::from_slice(&raw)?)
    });
    host::serve_with_admission(
        server_sock,
        uid,
        &mut catalog,
        &gate,
        &files,
        &worker,
        |prio| shedder_ref.admit(prio, high),
    )
    .await?;
    let ingest_reply = client.join().expect("client panicked")?;
    assert_eq!(ingest_reply["status"], "error");
    assert_eq!(ingest_reply["error"], "Limit");
    assert_eq!(ingest_reply["retry"], "none");

    // Under the same high pressure, host.status (P1) stays admitted.
    let (server_sock, mut client_sock) = UnixStream::pair()?;
    let cmd_status = command(false);
    let client = std::thread::spawn(move || -> Result<serde_json::Value> {
        host::handshake(&mut client_sock)?;
        host::send(&mut client_sock, 1, &host::packet(&cmd_status, true))?;
        let raw = host::frame(&mut client_sock, 4)?;
        Ok(serde_json::from_slice(&raw)?)
    });
    host::serve_with_admission(
        server_sock,
        uid,
        &mut catalog,
        &gate,
        &files,
        &worker,
        |prio| shedder_ref.admit(prio, high),
    )
    .await?;
    let status_reply = client.join().expect("client panicked")?;
    assert_eq!(status_reply["status"], "ok");
    assert_eq!(status_reply["data"]["state"], "absent");

    // Saturated pressure (0.99): P1/P2/P3 shed, P0 reap_expired still preserves D07.
    let _ = payload;
    let crit = Pressure::new(0.99, 0.99, 0.99);
    assert!(shedder.admit(Priority::P0, crit).is_ok());
    assert_eq!(shedder.admit(Priority::P1, crit), Err(Error::Limit));
    assert_eq!(shedder.admit(Priority::P2, crit), Err(Error::Limit));
    assert_eq!(shedder.admit(Priority::P3, crit), Err(Error::Limit));

    let t = lab.task(true).await?;
    t.reserve(&mut lab.db, &lab.gate, 60000).await?;
    t.arm(&mut lab.db, &lab.gate).await?;
    query(
        "UPDATE fs.wrk_job SET state = 'leased', worker = 'dead-worker-shed',
         expires = clock_timestamp() - interval '10 seconds' WHERE job = $1",
    )
    .bind(&t.job)
    .execute(&mut lab.db)
    .await?;
    assert_eq!(reap_expired(&mut lab.db, &sha(b"reap-p0")).await?, 0);

    let snap = shedder.snapshot();
    assert_eq!(snap.admitted, [1, 1, 0, 0]);
    assert_eq!(snap.shed, [0, 1, 2, 1]);
    assert_eq!(snap.total_admitted, 2);
    assert_eq!(snap.total_shed, 4);
    assert_eq!(snap.max_pressure, 0.99);
    let mut metrics = observability(&mut lab.db).await?;
    metrics["load_shedder"] = serde_json::json!(snap);
    assert_eq!(metrics["schema"], "observability/1");
    assert_eq!(metrics["load_shedder"]["total_shed"], 4);
    Ok(())
}
