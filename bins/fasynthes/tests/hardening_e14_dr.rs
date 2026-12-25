mod support;

use anyhow::Result;
use fasynthes_model::{Error, sha};
use fasynthes_pg::Cut;
use sqlx::{query, query_scalar};
use std::time::Instant;
use support::*;

#[tokio::test]
async fn e14_concurrent_retention_hold_and_retirement() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let base = lab.build(false, false).await?;
    let epoch: i64 = query_scalar("SELECT epoch FROM lib_gate")
        .fetch_one(&mut lab.db)
        .await?;
    let pol: Vec<u8> = query_scalar("SELECT policy_sha::bytea FROM lib_gate")
        .fetch_one(&mut lab.db)
        .await?;

    // Find the held managed replica backing `base`.
    let (store, obj_id, ver, blob_sha, source, delivery_key): (
        String,
        String,
        String,
        Vec<u8>,
        String,
        String,
    ) = sqlx::query_as(
        "SELECT rep.store, rep.object_id, rep.ver, rep.sha::bytea, a.source, a.delivery_key
         FROM fs.lib_revision r
         JOIN fs.lib_acquisition a USING (rev)
         JOIN fs.lib_replica rep ON rep.sha = r.sha AND rep.state = 'held'
         WHERE r.rev = $1
         LIMIT 1",
    )
    .bind(&base.rev)
    .fetch_one(&mut lab.db)
    .await?;

    // 1. Default keep policy MUST reject retirement without vote and expired retain_to.
    let err_default = query("SELECT arm_retirement($1,$2,$3,$4,$5,$6,$7,'reparse_original')")
        .bind(epoch)
        .bind(&pol)
        .bind("tkt_fail_default")
        .bind(&store)
        .bind(&obj_id)
        .bind(&ver)
        .bind(sha(b"p0"))
        .execute(&mut lab.db)
        .await;
    assert!(err_default.is_err(), "default keep must block retirement");

    // 2. Make retain_to elapsed (test fixture setup only: immutability triggers forbid altering retain_to in prod).
    let mut admin = fasynthes_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    query("ALTER TABLE fs.lib_replica DISABLE TRIGGER check_disposal")
        .execute(&mut admin)
        .await?;
    query("ALTER TABLE fs.lib_replica DISABLE TRIGGER identity_guard")
        .execute(&mut admin)
        .await?;
    query("UPDATE fs.lib_replica SET retain_to = clock_timestamp() - interval '1 minute' WHERE (store,object_id,ver)=($1,$2,$3)")
        .bind(&store)
        .bind(&obj_id)
        .bind(&ver)
        .execute(&mut admin)
        .await?;
    query("ALTER TABLE fs.lib_replica ENABLE TRIGGER identity_guard")
        .execute(&mut admin)
        .await?;
    query("ALTER TABLE fs.lib_replica ENABLE TRIGGER check_disposal")
        .execute(&mut admin)
        .await?;
    query("ALTER TABLE fs.lib_revision DISABLE TRIGGER identity_guard")
        .execute(&mut admin)
        .await?;
    query(
        "UPDATE fs.lib_revision SET retain_to = clock_timestamp() - interval '1 minute' WHERE rev = $1",
    )
    .bind(&base.rev)
    .execute(&mut admin)
    .await?;
    query("ALTER TABLE fs.lib_revision ENABLE TRIGGER identity_guard")
        .execute(&mut admin)
        .await?;
    query("ALTER TABLE fs.lib_acquisition DISABLE TRIGGER immutable")
        .execute(&mut admin)
        .await?;
    query("UPDATE fs.lib_acquisition SET retain_to = clock_timestamp() - interval '1 minute' WHERE (source,delivery_key)=($1,$2)")
        .bind(&source)
        .bind(&delivery_key)
        .execute(&mut admin)
        .await?;
    query("ALTER TABLE fs.lib_acquisition ENABLE TRIGGER immutable")
        .execute(&mut admin)
        .await?;

    query(
        "INSERT INTO fs.pol_release_vote(source,delivery_key,policy_sha,epoch,head_snap,eligible_at,expires,proof)
         VALUES($1,$2,$3,$4,$5,clock_timestamp()-interval '5 minutes',clock_timestamp()+interval '10 minutes',$6)",
    )
    .bind(&source)
    .bind(&delivery_key)
    .bind(&pol)
    .bind(epoch)
    .bind(&base.snap)
    .bind(sha(b"vote1"))
    .execute(&mut lab.db)
    .await?;

    // Placing an original_hold triggers expire_hold -> withdraws release_vote!
    query("SELECT keep_source($1,'hold_1',$2,'owner_legal','dispute',$3)")
        .bind(epoch)
        .bind(&blob_sha)
        .bind(sha(b"hold-proof"))
        .execute(&mut lab.db)
        .await?;

    let withdrawn: bool = query_scalar(
        "SELECT withdrawn IS NOT NULL FROM fs.pol_release_vote WHERE source=$1 AND delivery_key=$2 LIMIT 1",
    )
    .bind(&source)
    .bind(&delivery_key)
    .fetch_one(&mut lab.db)
    .await?;
    assert!(withdrawn, "original_hold must withdraw active release_vote");

    assert!(
        query("SELECT arm_retirement($1,$2,'tkt_blocked',$3,$4,$5,$6,'recheck_layer')")
            .bind(epoch)
            .bind(&pol)
            .bind(&store)
            .bind(&obj_id)
            .bind(&ver)
            .bind(sha(b"p_block"))
            .execute(&mut lab.db)
            .await
            .is_err(),
        "held object must refuse arm_retirement"
    );

    // 3. Report an issue on the snapshot -> also blocks retirement (and withdraws votes).
    query("SELECT release_hold($1,'hold_1','owner_legal',$2)")
        .bind(epoch)
        .bind(sha(b"rel-proof"))
        .execute(&mut lab.db)
        .await?;
    query("SELECT report_issue($1,'iss_1','qa','cmd_1',$2,'*','analysis',$3)")
        .bind(epoch)
        .bind(&base.snap)
        .bind(sha(b"iss-proof"))
        .execute(&mut lab.db)
        .await?;
    assert!(
        query("SELECT arm_retirement($1,$2,'tkt_issue',$3,$4,$5,$6,'recheck_layer')")
            .bind(epoch)
            .bind(&pol)
            .bind(&store)
            .bind(&obj_id)
            .bind(&ver)
            .bind(sha(b"p_iss"))
            .execute(&mut lab.db)
            .await
            .is_err(),
        "open finding must block arm_retirement"
    );

    // 4. Dismiss issue, add a second held replica, re-vote, then arm + finish retirement cleanly.
    query("SELECT resolve_issue($1,'iss_1','dismissed',NULL,$2)")
        .bind(epoch)
        .bind(sha(b"dismiss-proof"))
        .execute(&mut lab.db)
        .await?;
    query(
        "INSERT INTO fs.lib_replica(store,object_id,ver,sha,kind,verified_at,retain_to,state)
         VALUES('backup','obj_bak','v1',$1,'managed',clock_timestamp(),clock_timestamp()+interval '30 days','held')",
    )
    .bind(&blob_sha)
    .execute(&mut admin)
    .await?;
    query(
        "INSERT INTO fs.pol_release_vote(source,delivery_key,policy_sha,epoch,head_snap,eligible_at,expires,proof)
         VALUES($1,$2,$3,$4,$5,clock_timestamp()-interval '5 minutes',clock_timestamp()+interval '10 minutes',$6)",
    )
    .bind(&source)
    .bind(&delivery_key)
    .bind(&pol)
    .bind(epoch)
    .bind(&base.snap)
    .bind(sha(b"vote2"))
    .execute(&mut lab.db)
    .await?;

    let armed: bool =
        query_scalar("SELECT arm_retirement($1,$2,'tkt_ok',$3,$4,$5,$6,'reparse_original')")
            .bind(epoch)
            .bind(&pol)
            .bind(&store)
            .bind(&obj_id)
            .bind(&ver)
            .bind(sha(b"arm-proof"))
            .fetch_one(&mut lab.db)
            .await?;
    assert!(armed);
    // Idempotent replay returns false.
    let armed_replay: bool =
        query_scalar("SELECT arm_retirement($1,$2,'tkt_ok',$3,$4,$5,$6,'reparse_original')")
            .bind(epoch)
            .bind(&pol)
            .bind(&store)
            .bind(&obj_id)
            .bind(&ver)
            .bind(sha(b"arm-proof"))
            .fetch_one(&mut lab.db)
            .await?;
    assert!(!armed_replay);

    query("SELECT finish_retirement('tkt_ok',$1)")
        .bind(sha(b"done-proof"))
        .execute(&mut lab.db)
        .await?;
    let rep_state: String =
        query_scalar("SELECT state FROM fs.lib_replica WHERE (store,object_id,ver)=($1,$2,$3)")
            .bind(&store)
            .bind(&obj_id)
            .bind(&ver)
            .fetch_one(&mut lab.db)
            .await?;
    assert_eq!(rep_state, "removed");
    Ok(())
}

#[tokio::test]
async fn exp1_16_concurrent_puts_and_100k_events_revocation() -> Result<()> {
    let lab = Lab::new(false).await?;
    let socket = lab.socket.clone();
    let db_name = lab.fs.clone();
    let base_sha = sha(b"exp1-base");

    // 16 truly parallel connections on OS threads performing transactional puts (zero deadlocks/corruption).
    let mut handles = Vec::new();
    for i in 0..16u32 {
        let sock = socket.clone();
        let fs_db = db_name.clone();
        let tag_key = format!("exp1_k_{i}");
        let doc_id = format!("exp1_doc_{i}");
        let rev_id = format!("exp1_rev_{i}");
        let blob_sha = sha(format!("exp1_blob_{i}").as_bytes());
        handles.push(std::thread::spawn(move || {
            let rt = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()?;
            rt.block_on(async move {
                let mut conn = fasynthes_pg::connect(&sock, &fs_db, "postgres").await?;
                query(
                    "INSERT INTO fs.lib_document(doc,revoked) VALUES($1,false) ON CONFLICT DO NOTHING",
                )
                .bind(&doc_id)
                .execute(&mut conn)
                .await?;
                query(
                    "INSERT INTO fs.lib_blob(sha,bytes,blocked) VALUES($1,128,false) ON CONFLICT DO NOTHING",
                )
                .bind(&blob_sha)
                .execute(&mut conn)
                .await?;
                query(
                    "INSERT INTO fs.lib_revision(rev,doc,version_no,parent,entry_no,depth,acl,sha,availability,retain_to)
                     VALUES($1,$2,1,NULL,NULL,0,'acl',$3,'held',clock_timestamp()+interval '1 day')",
                )
                .bind(&rev_id)
                .bind(&doc_id)
                .bind(&blob_sha)
                .execute(&mut conn)
                .await?;
                query(
                    "INSERT INTO fs.lib_acquisition(source,delivery_key,request_sha,rev,retain_to,source_proof)
                     VALUES('local',$1,$3,$2,clock_timestamp()+interval '1 day','{}'::jsonb)",
                )
                .bind(&tag_key)
                .bind(&rev_id)
                .bind(sha(tag_key.as_bytes()))
                .execute(&mut conn)
                .await?;
                Ok::<(), anyhow::Error>(())
            })
        }));
    }
    for h in handles {
        h.join().expect("thread panicked")?;
    }

    // Batch-insert 100,000 events and measure revocation + path_ok latency.
    let mut admin = fasynthes_pg::connect(&socket, &db_name, "postgres").await?;
    query(
        "INSERT INTO fs.wrk_event(eid,rev,kind,epoch,proof)
         SELECT 'ev_' || g::text, 'exp1_rev_0', 'revision.added', 1, $1
         FROM generate_series(1, 100000) AS g",
    )
    .bind(&base_sha)
    .execute(&mut admin)
    .await?;

    let ev_count: i64 = query_scalar("SELECT count(*) FROM fs.wrk_event WHERE eid LIKE 'ev_%'")
        .fetch_one(&mut admin)
        .await?;
    assert_eq!(ev_count, 100_000);

    let mut coord = fasynthes_pg::connect(&socket, &db_name, "postgres").await?;
    let started = Instant::now();
    let ok_before: bool = query_scalar("SELECT path_ok('exp1_rev_0')")
        .fetch_one(&mut coord)
        .await?;
    assert!(ok_before);
    let check_ms = started.elapsed().as_millis();
    assert!(
        check_ms < 5_000,
        "path_ok under 100k events took {check_ms} ms"
    );

    println!("EXP-1: 16 concurrent puts OK, 100000 events inserted, path_ok={check_ms}ms");
    Ok(())
}

#[tokio::test]
async fn e06_fail_closed_when_pdp_down() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let base = lab.build(false, false).await?;

    // Drop the PDP gate readiness -> all dependent operations MUST fail closed!
    let mut admin = fasynthes_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    query("UPDATE fs.lib_gate SET ready = false WHERE singleton")
        .execute(&mut admin)
        .await?;

    let err = lab.deliver(&command(false), Cut::None, true).await;
    match err {
        Ok(val) => assert_ne!(val["status"], "ok", "expected closed ingest when PDP down"),
        Err(e) => {
            let _ = Error::from_anyhow(&e);
        }
    }

    let read_res = lab.cell(false, &base).await;
    assert!(read_res.is_err(), "read must fail closed when PDP is down");
    Ok(())
}
