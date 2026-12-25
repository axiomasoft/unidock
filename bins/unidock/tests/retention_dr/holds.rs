use anyhow::Result;
use sqlx::{PgConnection, query, query_scalar};
use unidock_model::sha;

use crate::support::*;

struct ReplicaFixture {
    store: String,
    obj_id: String,
    ver: String,
    blob_sha: Vec<u8>,
    source: String,
    delivery_key: String,
}

async fn load_and_expire_replica(
    admin: &mut PgConnection,
    db: &mut PgConnection,
    rev: &str,
) -> Result<ReplicaFixture> {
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
    .bind(rev)
    .fetch_one(&mut *db)
    .await?;

    // Test fixture setup only: immutability triggers forbid altering retain_to in prod.
    query("ALTER TABLE fs.lib_replica DISABLE TRIGGER check_disposal")
        .execute(&mut *admin)
        .await?;
    query("ALTER TABLE fs.lib_replica DISABLE TRIGGER identity_guard")
        .execute(&mut *admin)
        .await?;
    query("UPDATE fs.lib_replica SET retain_to = clock_timestamp() - interval '1 minute' WHERE (store,object_id,ver)=($1,$2,$3)")
        .bind(&store)
        .bind(&obj_id)
        .bind(&ver)
        .execute(&mut *admin)
        .await?;
    query("ALTER TABLE fs.lib_replica ENABLE TRIGGER identity_guard")
        .execute(&mut *admin)
        .await?;
    query("ALTER TABLE fs.lib_replica ENABLE TRIGGER check_disposal")
        .execute(&mut *admin)
        .await?;
    query("ALTER TABLE fs.lib_revision DISABLE TRIGGER identity_guard")
        .execute(&mut *admin)
        .await?;
    query(
        "UPDATE fs.lib_revision SET retain_to = clock_timestamp() - interval '1 minute' WHERE rev = $1",
    )
    .bind(rev)
    .execute(&mut *admin)
    .await?;
    query("ALTER TABLE fs.lib_revision ENABLE TRIGGER identity_guard")
        .execute(&mut *admin)
        .await?;
    query("ALTER TABLE fs.lib_acquisition DISABLE TRIGGER immutable")
        .execute(&mut *admin)
        .await?;
    query("UPDATE fs.lib_acquisition SET retain_to = clock_timestamp() - interval '1 minute' WHERE (source,delivery_key)=($1,$2)")
        .bind(&source)
        .bind(&delivery_key)
        .execute(&mut *admin)
        .await?;
    query("ALTER TABLE fs.lib_acquisition ENABLE TRIGGER immutable")
        .execute(&mut *admin)
        .await?;

    Ok(ReplicaFixture {
        store,
        obj_id,
        ver,
        blob_sha,
        source,
        delivery_key,
    })
}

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

    // 2. Make retain_to elapsed.
    let mut admin = unidock_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    let _ = load_and_expire_replica(&mut admin, &mut lab.db, &base.rev).await?;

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
async fn e14_multi_owner_holds_and_concurrent_race() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let base = lab.build(false, false).await?;
    let epoch: i64 = query_scalar("SELECT epoch FROM lib_gate")
        .fetch_one(&mut lab.db)
        .await?;
    let pol: Vec<u8> = query_scalar("SELECT policy_sha::bytea FROM lib_gate")
        .fetch_one(&mut lab.db)
        .await?;

    let mut admin = unidock_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    let fx = load_and_expire_replica(&mut admin, &mut lab.db, &base.rev).await?;

    // Add a second held replica satisfying the reparse_original floor.
    query(
        "INSERT INTO fs.lib_replica(store,object_id,ver,sha,kind,verified_at,retain_to,state)
         VALUES('backup','obj_bak_multi','v1',$1,'managed',clock_timestamp(),clock_timestamp()+interval '30 days','held')",
    )
    .bind(&fx.blob_sha)
    .execute(&mut admin)
    .await?;

    // Place two holds from distinct owners.
    query("SELECT keep_source($1,'hold_legal',$2,'owner_legal','dispute',$3)")
        .bind(epoch)
        .bind(&fx.blob_sha)
        .bind(sha(b"hold-legal-proof"))
        .execute(&mut lab.db)
        .await?;
    query("SELECT keep_source($1,'hold_audit',$2,'owner_audit','audit',$3)")
        .bind(epoch)
        .bind(&fx.blob_sha)
        .bind(sha(b"hold-audit-proof"))
        .execute(&mut lab.db)
        .await?;

    // Wrong actor cannot release owner_legal's hold.
    assert!(
        query("SELECT release_hold($1,'hold_legal','owner_audit',$2)")
            .bind(epoch)
            .bind(sha(b"wrong-actor-proof"))
            .execute(&mut lab.db)
            .await
            .is_err(),
        "wrong owner must not release another owner's hold"
    );

    // Releasing only owner_legal still leaves owner_audit blocking retirement.
    query("SELECT release_hold($1,'hold_legal','owner_legal',$2)")
        .bind(epoch)
        .bind(sha(b"rel-legal-proof"))
        .execute(&mut lab.db)
        .await?;
    query(
        "INSERT INTO fs.pol_release_vote(source,delivery_key,policy_sha,epoch,head_snap,eligible_at,expires,proof)
         VALUES($1,$2,$3,$4,$5,clock_timestamp()-interval '5 minutes',clock_timestamp()+interval '10 minutes',$6)",
    )
    .bind(&fx.source)
    .bind(&fx.delivery_key)
    .bind(&pol)
    .bind(epoch)
    .bind(&base.snap)
    .bind(sha(b"vote-multi-1"))
    .execute(&mut lab.db)
    .await?;
    assert!(
        query("SELECT arm_retirement($1,$2,'tkt_still_held',$3,$4,$5,$6,'reparse_original')")
            .bind(epoch)
            .bind(&pol)
            .bind(&fx.store)
            .bind(&fx.obj_id)
            .bind(&fx.ver)
            .bind(sha(b"arm-blocked-proof"))
            .execute(&mut lab.db)
            .await
            .is_err(),
        "remaining hold from owner_audit must still block retirement"
    );

    // Release final hold; vote-multi-1 remains active (non-withdrawn), now race keep_source vs arm_retirement.
    query("SELECT release_hold($1,'hold_audit','owner_audit',$2)")
        .bind(epoch)
        .bind(sha(b"rel-audit-proof"))
        .execute(&mut lab.db)
        .await?;

    let barrier = std::sync::Arc::new(std::sync::Barrier::new(2));
    let (sock1, fs1, b1, sha1) = (
        lab.socket.clone(),
        lab.fs.clone(),
        barrier.clone(),
        fx.blob_sha.clone(),
    );
    let t_hold = std::thread::spawn(move || -> Result<bool> {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?;
        rt.block_on(async move {
            let mut conn = unidock_pg::connect(&sock1, &fs1, "coordinator").await?;
            query("SET search_path=fs,pg_catalog")
                .execute(&mut conn)
                .await?;
            b1.wait();
            let res = query("SELECT keep_source($1,'hold_host',$2,'owner_host','race',$3)")
                .bind(epoch)
                .bind(&sha1)
                .bind(sha(b"hold-host-proof"))
                .execute(&mut conn)
                .await;
            Ok(res.is_ok())
        })
    });

    let (sock2, fs2, b2, pol2, st2, obj2, ver2) = (
        lab.socket.clone(),
        lab.fs.clone(),
        barrier,
        pol.clone(),
        fx.store.clone(),
        fx.obj_id.clone(),
        fx.ver.clone(),
    );
    let t_arm = std::thread::spawn(move || -> Result<bool> {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?;
        rt.block_on(async move {
            let mut conn = unidock_pg::connect(&sock2, &fs2, "coordinator").await?;
            query("SET search_path=fs,pg_catalog")
                .execute(&mut conn)
                .await?;
            b2.wait();
            let res = query_scalar::<_, bool>(
                "SELECT arm_retirement($1,$2,'tkt_race',$3,$4,$5,$6,'reparse_original')",
            )
            .bind(epoch)
            .bind(&pol2)
            .bind(&st2)
            .bind(&obj2)
            .bind(&ver2)
            .bind(sha(b"arm-race-proof"))
            .fetch_one(&mut conn)
            .await;
            Ok(matches!(res, Ok(true)))
        })
    });

    let hold_won = t_hold.join().expect("hold thread panicked")?;
    let arm_won = t_arm.join().expect("arm thread panicked")?;

    let state_after_race: String =
        query_scalar("SELECT state FROM fs.lib_replica WHERE (store,object_id,ver)=($1,$2,$3)")
            .bind(&fx.store)
            .bind(&fx.obj_id)
            .bind(&fx.ver)
            .fetch_one(&mut lab.db)
            .await?;

    if arm_won {
        assert_eq!(state_after_race, "retiring");
        let ret_count: i64 =
            query_scalar("SELECT count(*) FROM fs.pol_retirement WHERE ticket='tkt_race'")
                .fetch_one(&mut lab.db)
                .await?;
        assert_eq!(ret_count, 1);
        query("SELECT finish_retirement('tkt_race',$1)")
            .bind(sha(b"finish-race-proof"))
            .execute(&mut lab.db)
            .await?;
    } else {
        assert!(
            hold_won,
            "if arm_retirement lost, keep_source must have succeeded"
        );
        assert_eq!(state_after_race, "held");
        query("SELECT release_hold($1,'hold_host','owner_host',$2)")
            .bind(epoch)
            .bind(sha(b"rel-host-proof"))
            .execute(&mut lab.db)
            .await?;
        query(
            "INSERT INTO fs.pol_release_vote(source,delivery_key,policy_sha,epoch,head_snap,eligible_at,expires,proof)
             VALUES($1,$2,$3,$4,$5,clock_timestamp()-interval '5 minutes',clock_timestamp()+interval '10 minutes',$6)",
        )
        .bind(&fx.source)
        .bind(&fx.delivery_key)
        .bind(&pol)
        .bind(epoch)
        .bind(&base.snap)
        .bind(sha(b"vote-after-race"))
        .execute(&mut lab.db)
        .await?;
        let armed: bool = query_scalar(
            "SELECT arm_retirement($1,$2,'tkt_after_race',$3,$4,$5,$6,'reparse_original')",
        )
        .bind(epoch)
        .bind(&pol)
        .bind(&fx.store)
        .bind(&fx.obj_id)
        .bind(&fx.ver)
        .bind(sha(b"arm-after-race-proof"))
        .fetch_one(&mut lab.db)
        .await?;
        assert!(armed);
        query("SELECT finish_retirement('tkt_after_race',$1)")
            .bind(sha(b"finish-after-race-proof"))
            .execute(&mut lab.db)
            .await?;
    }
    let final_state: String =
        query_scalar("SELECT state FROM fs.lib_replica WHERE (store,object_id,ver)=($1,$2,$3)")
            .bind(&fx.store)
            .bind(&fx.obj_id)
            .bind(&fx.ver)
            .fetch_one(&mut lab.db)
            .await?;
    assert_eq!(final_state, "removed");
    println!("E14 multi-owner & race OK: hold_won={hold_won}, arm_won={arm_won}");
    Ok(())
}
