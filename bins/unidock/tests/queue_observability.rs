mod support;

use anyhow::Result;
use serde_json::{Value, json};
use sqlx::{query, query_scalar};
use support::*;
use unidock_cli::progress::{ProgressPolicy, QueueProgressState, evaluate_progress};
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

fn push_biff12_rec(buf: &mut Vec<u8>, id: u16, body: &[u8]) {
    if id < 0x80 {
        buf.push(id as u8);
    } else {
        buf.push(((id & 0x7F) | 0x80) as u8);
        buf.push((id >> 7) as u8);
    }
    let mut len = body.len();
    loop {
        let mut b = (len & 0x7F) as u8;
        len >>= 7;
        if len > 0 {
            b |= 0x80;
        }
        buf.push(b);
        if len == 0 {
            break;
        }
    }
    buf.extend_from_slice(body);
}

fn xl_wide(s: &str) -> Vec<u8> {
    let units: Vec<u16> = s.encode_utf16().collect();
    let mut out = (units.len() as u32).to_le_bytes().to_vec();
    for u in units {
        out.extend_from_slice(&u.to_le_bytes());
    }
    out
}

fn nul_sheet_xlsb() -> Result<Vec<u8>> {
    use std::io::Write;
    let mut wb = Vec::new();
    let mut sh1 = Vec::new();
    sh1.extend_from_slice(&0u32.to_le_bytes());
    sh1.extend_from_slice(&1u32.to_le_bytes());
    sh1.extend_from_slice(&xl_wide("rId1"));
    sh1.extend_from_slice(&xl_wide("a\0b"));
    push_biff12_rec(&mut wb, 0x009C, &sh1);

    let mut sheet1 = Vec::new();
    push_biff12_rec(&mut sheet1, 0x0091, &[]);
    push_biff12_rec(&mut sheet1, 0x0092, &[]);

    let content_types = br#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Override PartName="/xl/workbook.bin" ContentType="application/vnd.ms-excel.sheet.binary.macroEnabled.main"/>
</Types>"#;
    let root_rels = br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.bin"/>
</Relationships>"#;
    let wb_rels =
        br#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.bin"/>
</Relationships>"#;

    let mut zip = zip::ZipWriter::new(std::io::Cursor::new(Vec::new()));
    let entries: &[(&str, &[u8])] = &[
        ("[Content_Types].xml", content_types),
        ("_rels/.rels", root_rels),
        ("xl/workbook.bin", &wb),
        ("xl/_rels/workbook.bin.rels", wb_rels),
        ("xl/worksheets/sheet1.bin", &sheet1),
    ];
    for (name, body) in entries {
        zip.start_file(*name, zip::write::SimpleFileOptions::default())?;
        zip.write_all(body)?;
    }
    Ok(zip.finish()?.into_inner())
}

async fn accept_payload(
    lab: &Lab,
    key: &str,
    object_key: &str,
    origin: serde_json::Value,
    payload: &[u8],
) -> Result<(unidock_model::HostCommand, unidock_model::Accepted)> {
    let slot = origin.as_array().is_some_and(|items| !items.is_empty());
    let mut cmd = command(slot);
    cmd.delivery_key = key.into();
    cmd.external.object_key = object_key.into();
    cmd.origin = serde_json::from_value(origin)?;
    cmd.bytes = payload.len() as u64;
    cmd.sha = unidock_model::hash(payload);
    let reply = lab
        .exchange(
            packet(&cmd, false),
            Some(payload.to_vec()),
            unidock_pg::Cut::None,
            false,
        )
        .await?;
    anyhow::ensure!(reply["status"] == "ok", "ingest error {}", reply["error"]);
    let acc: unidock_model::Accepted = serde_json::from_value(reply["data"].clone())?;
    Ok((cmd, acc))
}

async fn snapshot_state(db: &mut sqlx::PgConnection, rev: &str) -> Result<String> {
    Ok(
        query_scalar("SELECT state FROM lib_snapshot WHERE rev = $1 ORDER BY snap DESC LIMIT 1")
            .bind(rev)
            .fetch_one(db)
            .await?,
    )
}

#[tokio::test]
async fn aud0001_revoke_during_build_resumes_stuck_and_seals_three_texts() -> Result<()> {
    use std::collections::BTreeMap;
    use std::time::Instant;
    use unidock_cli::queue_guard::{QueueBackoff, drain_one_with};
    use unidock_core::PolicyGate;

    let mut lab = Lab::new(false).await?;
    let mut docs = BTreeMap::new();

    // Accept and seal document `a` (tagged with the origin we will revoke).
    let (a_cmd, a_acc) = accept_payload(
        &lab,
        "doc-a",
        "obj-a",
        serde_json::json!([{"kind":"document","id":"17","version":"51","ordinal":3,"inventory":"list-8"}]),
        b"revokable document\n",
    )
    .await?;
    unidock_cli::Runtime {
        db: &mut lab.db,
        files: &lab.files,
        worker: &lab.worker,
        policy: &lab.gate,
    }
    .build(&a_cmd, &a_acc, false)
    .await?;

    // Accept `stuck` and plan its read jobs on epoch 1 without sealing it.
    let xlsx = book()?;
    let (stuck_cmd, stuck_acc) =
        accept_payload(&lab, "doc-stuck", "obj-stuck", serde_json::json!([]), &xlsx).await?;
    let spec = unidock_cli::reader_spec(&lab.worker)?;
    let (snap, _obj) = unidock_pg::blocks::start(
        &mut lab.db,
        &stuck_cmd,
        &stuck_acc,
        &lab.gate.require(&stuck_cmd, "build")?,
        &spec,
    )
    .await?;
    let mut session = lab.worker.start()?;
    session.begin(&xlsx, Some(&snap))?;
    let inv = loop {
        let msg = session.receive()?;
        if msg["op"] != "Checkpoint" {
            break msg;
        }
        session.resume(msg["layer"].as_str().expect("layer"))?;
    };
    let locators = inv["data"]["sheets"].as_array().expect("sheets").clone();
    drop(session);
    let epoch1 = lab.gate.require(&stuck_cmd, "plan")?.epoch;
    unidock_pg::blocks::plan(&mut lab.db, &snap, &locators, epoch1).await?;
    docs.insert(stuck_acc.rev.clone(), (stuck_cmd, stuck_acc.clone()));

    // Revoking `a` bumps the epoch from 1 to 2 while `stuck` remains in `building`.
    lab.revoke().await?;

    // Accept 3 ordinary text documents after the revoke.
    let mut text_revs = Vec::new();
    for (idx, body) in [b"text one\n".as_slice(), b"text two\n", b"text three\n"]
        .into_iter()
        .enumerate()
    {
        let (c, r) = accept_payload(
            &lab,
            &format!("doc-t{idx}"),
            &format!("obj-t{idx}"),
            serde_json::json!([]),
            body,
        )
        .await?;
        text_revs.push(r.rev.clone());
        docs.insert(r.rev.clone(), (c, r));
    }

    let mut backoff = QueueBackoff::default();
    let now = Instant::now();
    let worker = lab.worker.clone();
    let files = lab.files.clone();
    let gate = lab.gate.clone();

    for expected in std::iter::once(&stuck_acc.rev).chain(&text_revs) {
        let progressed = drain_one_with(
            &mut lab.db,
            &mut backoff,
            &lab.worker,
            1,
            now,
            async |db, rev| {
                assert_eq!(rev, expected);
                let (c, r) = docs.get(rev).expect("doc");
                unidock_cli::Runtime {
                    db,
                    files: &files,
                    worker: &worker,
                    policy: &gate,
                }
                .build(c, r, false)
                .await?;
                Ok(())
            },
        )
        .await?;
        assert!(progressed);
        assert!(!backoff.is_deferred(expected, now));
        assert_eq!(snapshot_state(&mut lab.db, expected).await?, "sealed");
    }
    assert_eq!(pending_read_count(&mut lab.db).await?, 0);
    Ok(())
}

#[tokio::test]
async fn aud0001_nul_xlsb_and_22p05_defer_and_seal_three_texts() -> Result<()> {
    use std::collections::BTreeMap;
    use std::time::Instant;
    use unidock_cli::queue_guard::{QueueBackoff, drain_one_with};

    let mut lab = Lab::new(false).await?;
    let mut docs = BTreeMap::new();

    // After TASK-0004/TASK-0005, XLSB with a NUL byte in a sheet name is rejected at ingest.
    let xlsb = nul_sheet_xlsb()?;
    let mut bad_cmd = command(false);
    bad_cmd.delivery_key = "doc-nul".into();
    bad_cmd.external.object_key = "obj-nul".into();
    bad_cmd.bytes = xlsb.len() as u64;
    bad_cmd.sha = unidock_model::hash(&xlsb);
    let reject = lab
        .exchange(
            packet(&bad_cmd, false),
            Some(xlsb),
            unidock_pg::Cut::None,
            false,
        )
        .await?;
    assert_eq!(reject["status"], "error");
    assert_eq!(reject["error"], "ambiguous");
    let revs: i64 = query_scalar("SELECT count(*)::bigint FROM lib_revision")
        .fetch_one(&mut lab.db)
        .await?;
    assert_eq!(revs, 0);

    let mut text_revs = Vec::new();
    for (idx, body) in [
        b"after nul 1\n".as_slice(),
        b"after nul 2\n",
        b"after nul 3\n",
    ]
    .into_iter()
    .enumerate()
    {
        let (c, r) = accept_payload(
            &lab,
            &format!("doc-ok{idx}"),
            &format!("obj-ok{idx}"),
            serde_json::json!([]),
            body,
        )
        .await?;
        text_revs.push(r.rev.clone());
        docs.insert(r.rev.clone(), (c, r));
    }

    let mut backoff = QueueBackoff::default();
    let now = Instant::now();
    let worker = lab.worker.clone();
    let files = lab.files.clone();
    let gate = lab.gate.clone();

    for _ in 0..3 {
        let progressed = drain_one_with(
            &mut lab.db,
            &mut backoff,
            &lab.worker,
            1,
            now,
            async |db, rev| {
                let (c, r) = docs.get(rev).expect("doc");
                unidock_cli::Runtime {
                    db,
                    files: &files,
                    worker: &worker,
                    policy: &gate,
                }
                .build(c, r, false)
                .await?;
                Ok(())
            },
        )
        .await?;
        assert!(progressed);
    }

    for rev in &text_revs {
        assert_eq!(snapshot_state(&mut lab.db, rev).await?, "sealed");
    }
    Ok(())
}

#[tokio::test]
async fn aud0001_pg_22p05_defers_and_seals_next_text() -> Result<()> {
    use std::collections::BTreeMap;
    use std::time::Instant;
    use unidock_cli::queue_guard::{QueueBackoff, drain_one_with, sqlstate_tag, sqlx_error};

    let mut lab = Lab::new(false).await?;
    let mut docs = BTreeMap::new();

    let (bad_cmd, bad_acc) = accept_payload(
        &lab,
        "doc-22p05",
        "obj-22p05",
        serde_json::json!([]),
        b"bad payload\n",
    )
    .await?;
    docs.insert(bad_acc.rev.clone(), (bad_cmd, bad_acc.clone()));
    let (good_cmd, good_acc) = accept_payload(
        &lab,
        "doc-good",
        "obj-good",
        serde_json::json!([]),
        b"good payload\n",
    )
    .await?;
    docs.insert(good_acc.rev.clone(), (good_cmd, good_acc.clone()));

    let mut backoff = QueueBackoff::default();
    let now = Instant::now();
    let worker = lab.worker.clone();
    let files = lab.files.clone();
    let gate = lab.gate.clone();

    let first = drain_one_with(
        &mut lab.db,
        &mut backoff,
        &lab.worker,
        1,
        now,
        async |db, rev| {
            if rev == bad_acc.rev {
                query("SELECT '{\"a\":\"\\u0000\"}'::jsonb")
                    .execute(db)
                    .await?;
                return Ok(());
            }
            let (c, r) = docs.get(rev).expect("doc");
            unidock_cli::Runtime {
                db,
                files: &files,
                worker: &worker,
                policy: &gate,
            }
            .build(c, r, false)
            .await?;
            Ok(())
        },
    )
    .await;
    let err = first.expect_err("22P05 must be returned");
    let sql_err = sqlx_error(&err).expect("sqlx error");
    assert_eq!(sqlstate_tag(sql_err), "22P05");
    assert!(backoff.is_deferred(&bad_acc.rev, now));

    let progressed = drain_one_with(
        &mut lab.db,
        &mut backoff,
        &lab.worker,
        1,
        now,
        async |db, rev| {
            let (c, r) = docs.get(rev).expect("doc");
            unidock_cli::Runtime {
                db,
                files: &files,
                worker: &worker,
                policy: &gate,
            }
            .build(c, r, false)
            .await?;
            Ok(())
        },
    )
    .await?;
    assert!(progressed);
    assert_eq!(snapshot_state(&mut lab.db, &good_acc.rev).await?, "sealed");
    Ok(())
}

#[tokio::test]
async fn aud0001_shared_db_error_does_not_defer_document() -> Result<()> {
    use std::time::Instant;
    use unidock_cli::queue_guard::{QueueBackoff, drain_one_with, sqlx_error};

    let mut lab = Lab::new(false).await?;
    let (cmd, acc) = accept_payload(
        &lab,
        "doc-shared",
        "obj-shared",
        serde_json::json!([]),
        b"retry immediately\n",
    )
    .await?;

    let mut backoff = QueueBackoff::default();
    let now = Instant::now();

    let err1 = drain_one_with(
        &mut lab.db,
        &mut backoff,
        &lab.worker,
        1,
        now,
        async |_db, _rev| Err(anyhow::Error::new(sqlx::Error::PoolTimedOut)),
    )
    .await
    .expect_err("pool timeout must fail");
    assert!(matches!(sqlx_error(&err1), Some(sqlx::Error::PoolTimedOut)));
    assert!(!backoff.is_deferred(&acc.rev, now));
    assert!(backoff.active_skips(now).is_empty());

    let err2 = drain_one_with(
        &mut lab.db,
        &mut backoff,
        &lab.worker,
        1,
        now,
        async |_db, _rev| {
            let io = sqlx::Error::Io(std::io::Error::new(
                std::io::ErrorKind::ConnectionReset,
                "reset",
            ));
            Err(anyhow::Error::new(io).context("wrapped infra failure"))
        },
    )
    .await
    .expect_err("io error must fail");
    assert!(matches!(sqlx_error(&err2), Some(sqlx::Error::Io(_))));
    assert!(!backoff.is_deferred(&acc.rev, now));
    assert!(backoff.active_skips(now).is_empty());

    let worker = lab.worker.clone();
    let files = lab.files.clone();
    let gate = lab.gate.clone();
    let progressed = drain_one_with(
        &mut lab.db,
        &mut backoff,
        &lab.worker,
        1,
        now,
        async |db, _rev| {
            unidock_cli::Runtime {
                db,
                files: &files,
                worker: &worker,
                policy: &gate,
            }
            .build(&cmd, &acc, false)
            .await?;
            Ok(())
        },
    )
    .await?;
    assert!(progressed);
    assert_eq!(snapshot_state(&mut lab.db, &acc.rev).await?, "sealed");
    Ok(())
}

async fn pending_read_count(db: &mut sqlx::PgConnection) -> Result<u64> {
    let pending: i64 = query_scalar("SELECT count(*)::bigint FROM pending_read")
        .fetch_one(db)
        .await?;
    Ok(pending.max(0) as u64)
}

fn check_progress(obs: &Value, state: &QueueProgressState, reasons: &[&str]) -> Value {
    let report = evaluate_progress(obs, Some(state), ProgressPolicy::default());
    assert_eq!(report["schema"], "progress/1");
    assert_eq!(report["ok"], reasons.is_empty());
    assert_eq!(report["stalled_reasons"], json!(reasons));
    report
}

async fn check_stale_building(lab: &mut Lab, snap: &str) -> Result<()> {
    use sqlx::Connection;

    // A rebuild can stall while the previous seal is still readable. The ident
    // domain also permits non-UUID keys, which must not break observability.
    let mut tx = lab.db.begin().await?;
    query(
        "INSERT INTO fs.lib_snapshot(snap,rev,reader,build_key,state,inventory)
         SELECT v.id, s.rev, s.reader, v.key, 'building', 'unknown'
         FROM fs.lib_snapshot s CROSS JOIN (VALUES
            (uuidv7(interval '-6 minutes')::text, sha256('stale')),
            ('legacy', sha256('legacy'))
         ) AS v(id, key) WHERE s.snap = $1",
    )
    .bind(snap)
    .execute(&mut *tx)
    .await?;
    let obs = observability(&mut tx).await?;
    let out = check_progress(&obs, &QueueProgressState::default(), &["stale_building"]);
    assert_eq!(out["stale_building_count"], 1);
    assert_eq!(out["pending_count"], 0);
    let seal: Value = query_scalar(
        "SELECT to_jsonb(ts) FROM fs.wrk_event WHERE snap = $1 AND kind = 'snapshot.sealed'",
    )
    .bind(snap)
    .fetch_one(&mut *tx)
    .await?;
    assert_eq!(out["last_sealed_at"], seal);
    tx.rollback().await?;
    Ok(())
}

async fn insert_earlier_receipt(
    lab: &Lab,
    mut cmd: unidock_model::HostCommand,
    rev: &str,
) -> Result<()> {
    // Acquisitions are immutable. Add a second valid receipt for the same revision.
    cmd.delivery_key = "older".into();
    let mut admin = unidock_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    query(
        "INSERT INTO fs.lib_acquisition(source,delivery_key,request_sha,rev,retain_to,received_at,source_proof)
         SELECT source,$2,$3,rev,retain_to,clock_timestamp() - interval '6 minutes',source_proof
         FROM fs.lib_acquisition WHERE rev = $1",
    )
    .bind(rev)
    .bind(&cmd.delivery_key)
    .bind(cmd.fingerprint())
    .execute(&mut admin)
    .await?;
    Ok(())
}

fn check_empty_progress(obs: &Value) {
    assert_eq!(obs["schema"], "observability/1");
    for key in [
        "expired_leases",
        "n_dead_tup",
        "max_backend_xmin_age",
        "goodput_jobs",
        "goodput_snapshots",
        "attempts_total",
        "consumer_lag_max",
    ] {
        assert!(obs[key].is_i64(), "{key}");
    }
    assert!(obs["consumer_lag_by_consumer"].is_array());
    let clean = check_progress(obs, &QueueProgressState::default(), &[]);
    assert_eq!(clean["pending_count"], 0);
    for key in [
        "oldest_pending_age_s",
        "last_sealed_at",
        "seconds_since_last_seal",
    ] {
        assert_eq!(obs.get(key), Some(&Value::Null), "{key}");
    }
}

#[tokio::test]
async fn aud0007_progress_reports_all_stall_scenarios() -> Result<()> {
    use std::time::Instant;
    use unidock_cli::queue_guard::{QueueBackoff, drain_one_with};

    let mut lab = Lab::new(false).await?;
    let mut state = QueueProgressState::default();
    check_empty_progress(&observability(&mut lab.db).await?);
    let base = lab.build(false, false).await?;
    check_stale_building(&mut lab, &base.snap).await?;
    let (cmd, acc) = accept_payload(&lab, "pending", "next", json!([]), b"pending\n").await?;
    let mut backoff = QueueBackoff::default();
    for _ in 0..3 {
        let result = drain_one_with(
            &mut lab.db,
            &mut backoff,
            &lab.worker,
            1,
            Instant::now(),
            async |_, _| Err(sqlx::Error::PoolTimedOut.into()),
        )
        .await;
        assert!(result.is_err());
        state.record(&result, backoff.active_count(Instant::now()));
    }
    let obs = observability(&mut lab.db).await?;
    let failed = check_progress(&obs, &state, &["consecutive_failures"]);
    assert_eq!(failed["consecutive_queue_failures"], 3);
    assert_eq!(failed["deferred_revisions"], 0);
    lab.reconnect().await?;
    assert_eq!(lab.cell(false, &base).await?["cache"]["lexeme"], "600");

    insert_earlier_receipt(&lab, cmd, &acc.rev).await?;
    let obs = observability(&mut lab.db).await?;
    let old = check_progress(
        &obs,
        &state,
        &["consecutive_failures", "pending_age_exceeded"],
    );
    assert_eq!(old["pending_count"], 1);
    assert!(old["oldest_pending_age_s"].as_f64().unwrap() >= 300.0);

    let result = drain_one_with(
        &mut lab.db,
        &mut backoff,
        &lab.worker,
        1,
        Instant::now(),
        async |db, rev| {
            let (_, cmd, receipt) = unidock_pg::binding(db, rev).await?;
            unidock_cli::Runtime {
                db,
                files: &lab.files,
                worker: &lab.worker,
                policy: &lab.gate,
            }
            .build(&cmd, &receipt, false)
            .await?;
            Ok(())
        },
    )
    .await;
    state.record(&result, backoff.active_count(Instant::now()));
    assert!(result?);
    let obs = observability(&mut lab.db).await?;
    let recovered = check_progress(&obs, &state, &[]);
    assert_eq!(recovered["consecutive_queue_failures"], 0);
    assert_eq!(recovered["pending_count"], 0);
    assert!(recovered["last_sealed_at"].is_string());
    assert!(recovered["seconds_since_last_seal"].as_f64().unwrap() >= 0.0);
    assert_eq!(obs["goodput_snapshots"], 2);

    query("UPDATE fs.lib_replica SET state = 'lost' WHERE sha = (SELECT sha FROM fs.lib_revision WHERE rev = $1)")
        .bind(&acc.rev)
        .execute(&mut lab.db)
        .await?;
    let obs = observability(&mut lab.db).await?;
    let lost = check_progress(&obs, &state, &["lost_replicas"]);
    assert_eq!(lost["lost_replicas"], 1);
    assert_eq!(
        unidock_pg::queue::metrics(&mut lab.db).await?["ready"],
        true
    );
    Ok(())
}

#[tokio::test]
async fn aud0003_queue_length_does_not_block_drain_at_103_127_128() -> Result<()> {
    use std::collections::BTreeMap;
    use std::time::Instant;
    use unidock_cli::queue_guard::{QueueBackoff, drain_one_with};
    use unidock_core::hardening::SharedShedder;

    let mut lab = Lab::new(false).await?;
    let mut docs = BTreeMap::new();
    for idx in 0..128u64 {
        let body = format!("queue drain doc {idx}\n");
        let (c, r) = accept_payload(
            &lab,
            &format!("doc-q-{idx}"),
            &format!("obj-q-{idx}"),
            serde_json::json!([]),
            body.as_bytes(),
        )
        .await?;
        docs.insert(r.rev.clone(), (c, r));
    }

    assert_eq!(pending_read_count(&mut lab.db).await?, 128);
    let shedder = SharedShedder::new();
    let mut backoff = QueueBackoff::default();
    let now = Instant::now();
    let worker = lab.worker.clone();
    let files = lab.files.clone();
    let gate = lab.gate.clone();

    // Disk and memory pressure still block drain when queue is saturated at 128.
    let disk_full = Pressure::from_counts(128, 128, 85, 100, 0, 0);
    assert_eq!(disk_full.disk_ratio, 0.85);
    assert_eq!(
        shedder.admit_drain(Priority::P2, disk_full),
        Err(Error::Limit)
    );
    assert_eq!(pending_read_count(&mut lab.db).await?, 128);

    let mem_full = Pressure::from_counts(128, 128, 0, 0, 85, 100);
    assert_eq!(mem_full.memory_ratio, 0.85);
    assert_eq!(
        shedder.admit_drain(Priority::P2, mem_full),
        Err(Error::Limit)
    );
    assert_eq!(pending_read_count(&mut lab.db).await?, 128);

    for (expected_before, expected_after) in [(128u64, 127u64), (127, 126), (103, 102)] {
        while pending_read_count(&mut lab.db).await? > expected_before {
            let progressed = drain_one_with(
                &mut lab.db,
                &mut backoff,
                &lab.worker,
                1,
                now,
                async |db, rev| {
                    let (c, r) = docs.get(rev).expect("doc");
                    unidock_cli::Runtime {
                        db,
                        files: &files,
                        worker: &worker,
                        policy: &gate,
                    }
                    .build(c, r, false)
                    .await?;
                    Ok(())
                },
            )
            .await?;
            assert!(progressed);
        }
        let pending = pending_read_count(&mut lab.db).await?;
        assert_eq!(pending, expected_before);
        let p = Pressure::from_counts(pending, 128, 0, 0, 0, 0);
        // Intake admission stays blocked at 103, 127, and 128 (>= 0.80).
        assert_eq!(shedder.admit(Priority::P2, p), Err(Error::Limit));
        // Drain admission succeeds and preserves the real queue_ratio for metrics.
        assert_eq!(shedder.admit_drain(Priority::P2, p), Ok(()));
        let snap = shedder.snapshot();
        assert_eq!(snap.pressure.queue_ratio, pending as f64 / 128.0);
        assert_eq!(snap.max_pressure, pending as f64 / 128.0);
        let progressed = drain_one_with(
            &mut lab.db,
            &mut backoff,
            &lab.worker,
            1,
            now,
            async |db, rev| {
                let (c, r) = docs.get(rev).expect("doc");
                unidock_cli::Runtime {
                    db,
                    files: &files,
                    worker: &worker,
                    policy: &gate,
                }
                .build(c, r, false)
                .await?;
                Ok(())
            },
        )
        .await?;
        assert!(progressed);
        assert_eq!(pending_read_count(&mut lab.db).await?, expected_after);
    }

    // At 102 (102/128 = 0.796875 < 0.80), intake admission opens again.
    let p102 = Pressure::from_counts(102, 128, 0, 0, 0, 0);
    assert_eq!(shedder.admit(Priority::P2, p102), Ok(()));
    assert_eq!(shedder.snapshot().pressure.queue_ratio, 102.0 / 128.0);
    Ok(())
}
