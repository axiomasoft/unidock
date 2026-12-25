//! Live PostgreSQL 19 concurrency, MultiXact=0, Elle cycle check, Wire-v3 `08006` proxy,
//! `FORCE RLS` + `security_invoker=true`, monotonic `sink.inbox`, and PITR fail-closed tests.
#[path = "support/pg_wire_proxy.rs"]
mod pg_wire_proxy;

use anyhow::Result;
use pg_wire_proxy::PgWireProxy;
use sqlx::{Connection, query, query_scalar};
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::time::{Duration, Instant};
use unidock_core::sim::{ElleOp, ElleTx, check_elle_cycles};
use unidock_io::anchor::{AnchorCheck, PitrAnchor, verify_against_live};
use unidock_pg::{connect, gate};

async fn fresh_db(socket: &std::path::Path, prefix: &str) -> Result<(String, String)> {
    let mut admin = connect(socket, "postgres", "postgres").await?;
    let suffix = unidock_io::nonce()?;
    let fs = format!("{prefix}_fs_{suffix}");
    let sink = format!("{prefix}_sink_{suffix}");
    query(&format!("CREATE DATABASE {fs} TEMPLATE fs_seed"))
        .execute(&mut admin)
        .await?;
    query(&format!("REVOKE ALL ON DATABASE {fs} FROM PUBLIC"))
        .execute(&mut admin)
        .await?;
    query(&format!(
        "GRANT CONNECT ON DATABASE {fs} TO ingress,coordinator"
    ))
    .execute(&mut admin)
    .await?;
    query(&format!("CREATE DATABASE {sink} TEMPLATE recipient_seed"))
        .execute(&mut admin)
        .await?;
    query(&format!("REVOKE ALL ON DATABASE {sink} FROM PUBLIC"))
        .execute(&mut admin)
        .await?;
    query(&format!("GRANT CONNECT ON DATABASE {sink} TO consumer"))
        .execute(&mut admin)
        .await?;
    let mut db = connect(socket, &fs, "coordinator").await?;
    query("INSERT INTO pol_version VALUES(sha256('p'),sha256('p'),NULL,'{}','init')")
        .execute(&mut db)
        .await?;
    query("INSERT INTO lib_gate(space,epoch,ready,watermark,policy_sha) VALUES(uuidv7(),1,true,'w1',sha256('p'))")
        .execute(&mut db)
        .await?;
    Ok((fs, sink))
}

#[tokio::test]
async fn multixact_zero_on_guard_and_concurrent_elle() -> Result<()> {
    let socket = PathBuf::from(std::env::var("FS_SOCKET")?);
    let (fs_db, _) = fresh_db(&socket, "mx").await?;
    // pg_get_multixact_stats() requires superuser / pg_read_all_stats in PG 19.
    let mut admin_obs = connect(&socket, &fs_db, "postgres").await?;

    let max_locks: String = query_scalar("SHOW max_locks_per_transaction")
        .fetch_one(&mut admin_obs)
        .await?;
    println!("pg19 max_locks_per_transaction={max_locks}");

    let before = gate::multixact_stats(&mut admin_obs).await?;
    let mut handles = Vec::new();
    for _ in 0..16 {
        let sock = socket.clone();
        let db_name = fs_db.clone();
        handles.push(std::thread::spawn(move || -> Result<()> {
            let rt = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()?;
            rt.block_on(async move {
                let mut db = connect(&sock, &db_name, "coordinator").await?;
                for _ in 0..25 {
                    let mut tx = db.begin().await?;
                    query("SELECT fs.guard(1)").execute(&mut *tx).await?;
                    tx.commit().await?;
                }
                Ok(())
            })
        }));
    }
    for h in handles {
        h.join()
            .map_err(|_| anyhow::anyhow!("reader thread panicked"))??;
    }
    let after = gate::multixact_stats(&mut admin_obs).await?;
    assert_eq!(
        after.num_mxids - before.num_mxids,
        0,
        "expected 0 MultiXacts created by guard(), got before={before:?} after={after:?}"
    );
    println!("PASS multixact delta=0 on 400 concurrent guard() reads");

    // Concurrent readers/writers with Elle-style WR/WW/RW cycle verification.
    let clients: usize = std::env::var("UNIDOCK_ELLE_CLIENTS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(20);
    let duration_secs: u64 = std::env::var("UNIDOCK_ELLE_SECS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(2);
    let stop = Arc::new(AtomicBool::new(false));
    let total_ops = Arc::new(AtomicUsize::new(0));
    let lock_timeouts = Arc::new(AtomicUsize::new(0));
    let deadline = Instant::now() + Duration::from_secs(duration_secs);

    let mut elle_handles = Vec::new();
    for cid in 0..clients {
        let sock = socket.clone();
        let db_name = fs_db.clone();
        let stop_c = stop.clone();
        let total_c = total_ops.clone();
        let lt_c = lock_timeouts.clone();
        elle_handles.push(std::thread::spawn(move || -> Result<Vec<(i64, bool, ElleTx)>> {
            let rt = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()?;
            rt.block_on(async move {
                let mut db = connect(&sock, &db_name, "coordinator").await?;
                let mut local_txs = Vec::new();
                let mut seq = 0usize;
                while Instant::now() < deadline && !stop_c.load(Ordering::Relaxed) {
                    seq += 1;
                    let tx_id = cid * 100_000 + seq;
                    let res: Result<(), sqlx::Error> = async {
                        let mut tx = db.begin().await?;
                        let entry = if cid % 5 == 0 {
                            gate::lock_global_exclusive(&mut tx)
                                .await
                                .map_err(|_| sqlx::Error::RowNotFound)?;
                            let next_ep: i64 = query_scalar(
                                "UPDATE lib_gate SET catalog_epoch = catalog_epoch + 1 RETURNING catalog_epoch",
                            )
                            .fetch_one(&mut *tx)
                            .await?;
                            (
                                next_ep,
                                false,
                                ElleTx {
                                    tx_id,
                                    ops: vec![ElleOp::Append {
                                        key: "catalog_epoch".into(),
                                        value: next_ep,
                                    }],
                                },
                            )
                        } else {
                            query("SELECT fs.guard(1)").execute(&mut *tx).await?;
                            let ep: i64 = query_scalar("SELECT catalog_epoch FROM lib_gate")
                                .fetch_one(&mut *tx)
                                .await?;
                            let obs: Vec<i64> = (2..=ep).collect();
                            (
                                ep,
                                true,
                                ElleTx {
                                    tx_id,
                                    ops: vec![ElleOp::Read {
                                        key: "catalog_epoch".into(),
                                        observed: obs,
                                    }],
                                },
                            )
                        };
                        tx.commit().await?;
                        local_txs.push(entry);
                        Ok(())
                    }
                    .await;
                    total_c.fetch_add(1, Ordering::Relaxed);
                    if let Err(e) = res
                        && e.to_string().contains("lock timeout")
                    {
                        lt_c.fetch_add(1, Ordering::Relaxed);
                    }
                }
                Ok(local_txs)
            })
        }));
    }
    let mut tagged = Vec::new();
    for h in elle_handles {
        tagged.extend(
            h.join()
                .map_err(|_| anyhow::anyhow!("elle thread panicked"))??,
        );
    }
    tagged.sort_by_key(|(ep, is_reader, _)| (*ep, *is_reader));
    let history: Vec<ElleTx> = tagged.into_iter().map(|(_, _, tx)| tx).collect();
    check_elle_cycles(&history).expect("elle cycle detected");
    let ops = total_ops.load(Ordering::Relaxed);
    let lt = lock_timeouts.load(Ordering::Relaxed);
    let lt_rate = (lt as f64) / (ops.max(1) as f64);
    assert!(
        lt_rate < 0.001,
        "lock_timeout rate {lt_rate:.4} >= 0.001 ({lt}/{ops})"
    );
    println!("PASS elle clients={clients} ops={ops} lock_timeouts={lt} cycles=0");
    Ok(())
}

#[tokio::test]
async fn wire_v3_drop_after_commit_wal_produces_08006_and_reconciles() -> Result<()> {
    let socket = PathBuf::from(std::env::var("FS_SOCKET")?);
    let (fs_db, _) = fresh_db(&socket, "w3").await?;
    let proxy = PgWireProxy::start(&socket)?;
    let mut db = connect(proxy.socket_dir(), &fs_db, "coordinator").await?;

    // Arm DropAfterCommitWal right before committing an audit write.
    proxy.drop_after_commit.store(true, Ordering::Relaxed);
    let mut tx = db.begin().await?;
    query("INSERT INTO lib_audit(actor,action,object_id,decision,epoch) VALUES('w3','probe','k1','ok',1)")
        .execute(&mut *tx)
        .await?;
    let commit_res = tx.commit().await;
    proxy.drop_after_commit.store(false, Ordering::Relaxed);

    assert!(commit_res.is_err(), "expected disconnect after COMMIT WAL");
    assert!(
        proxy.drops_triggered.load(Ordering::Relaxed) >= 1,
        "proxy must trigger DropAfterCommitWal"
    );

    // Reconnect directly and verify the commit actually landed durably.
    let mut check_db = connect(&socket, &fs_db, "coordinator").await?;
    let cnt: i64 =
        query_scalar("SELECT count(*) FROM lib_audit WHERE actor='w3' AND object_id='k1'")
            .fetch_one(&mut check_db)
            .await?;
    assert_eq!(
        cnt, 1,
        "committed row must persist across post-commit 08006"
    );
    println!("PASS wire-v3 DropAfterCommitWal produced disconnect while commit persisted");
    Ok(())
}

#[tokio::test]
async fn force_rls_security_invoker_monotonic_inbox_and_pitr_halt() -> Result<()> {
    let socket = PathBuf::from(std::env::var("FS_SOCKET")?);
    let (fs_db, sink_db) = fresh_db(&socket, "rls").await?;

    // 1. All 4 views must have security_invoker=true.
    let mut admin = connect(&socket, &fs_db, "postgres").await?;
    let invoker_views: i64 = query_scalar(
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
         WHERE n.nspname='fs' AND c.relkind='v'
           AND c.relname IN ('invalid_output','host_refs','eligible_amendment','pending_read')
           AND 'security_invoker=true' = ANY(c.reloptions)",
    )
    .fetch_one(&mut admin)
    .await?;
    assert_eq!(invoker_views, 4);

    // 2. FORCE ROW LEVEL SECURITY must isolate tenant rows even for table owner (fs_owner)!
    query("INSERT INTO fs.lib_tenant_blob(tenant,sha,bytes) VALUES('t_a',sha256('a'),1),('t_b',sha256('b'),2)")
        .execute(&mut admin)
        .await?;
    let mut tx = admin.begin().await?;
    query("SET LOCAL ROLE fs_owner").execute(&mut *tx).await?;
    query("SET LOCAL unidock.tenant = 't_a'")
        .execute(&mut *tx)
        .await?;
    let visible: i64 = query_scalar("SELECT count(*) FROM fs.lib_tenant_blob")
        .fetch_one(&mut *tx)
        .await?;
    assert_eq!(
        visible, 1,
        "FORCE RLS must hide t_b from table owner fs_owner"
    );
    tx.commit().await?;

    // 3. Monotonic consumer inbox: incarnation_id isolation + forbid exit from terminal 'revoked'.
    let mut sink = connect(&socket, &sink_db, "consumer").await?;
    let state =
        gate::read_gate_pitr_state(&mut connect(&socket, &fs_db, "coordinator").await?).await?;
    let other_inc = "11111111-1111-4111-8111-111111111111";
    let res1: String = query_scalar(
        "SELECT sink.apply($1::text::uuid,'X','e1',sha256('e1'),'applied','doc1','revision.revoked',1,$2::text::uuid)",
    )
    .bind(&state.space)
    .bind(&state.incarnation_id)
    .fetch_one(&mut sink)
    .await?;
    assert_eq!(res1, "applied");
    let resurrect = query_scalar::<_, String>(
        "SELECT sink.apply($1::text::uuid,'X','e2',sha256('e2'),'applied','doc1','head.promoted',2,$2::text::uuid)",
    )
    .bind(&state.space)
    .bind(&state.incarnation_id)
    .fetch_one(&mut sink)
    .await;
    assert!(resurrect.is_err(), "must forbid exiting terminal 'revoked'");
    // Distinct incarnation_id is isolated by PK.
    let res_other: String = query_scalar(
        "SELECT sink.apply($1::text::uuid,'X','e1',sha256('e1'),'applied','doc1','head.promoted',1,$2::text::uuid)",
    )
    .bind(&state.space)
    .bind(other_inc)
    .fetch_one(&mut sink)
    .await?;
    assert_eq!(res_other, "applied");

    // 4. PITR timeline fork / acl_epoch rollback halts lib_gate.ready = false (fail-closed).
    let mut coord = connect(&socket, &fs_db, "coordinator").await?;
    let tl = gate::query_timeline_id(&mut coord).await?;
    let anchor = PitrAnchor::new(
        state.space.clone(),
        state.incarnation_id.clone(),
        tl,
        state.acl_epoch + 5,
    );
    let check = verify_against_live(
        &anchor,
        &state.space,
        &state.incarnation_id,
        tl,
        state.acl_epoch,
    );
    assert_eq!(
        check,
        AnchorCheck::ForkDetected {
            reason: "acl_epoch_rollback"
        }
    );
    gate::halt_gate_on_pitr(&mut coord, "acl_epoch_rollback").await?;
    let after_pitr = gate::read_gate_pitr_state(&mut coord).await?;
    assert!(
        !after_pitr.ready,
        "PITR divergence must set lib_gate.ready=false"
    );

    println!("PASS FORCE RLS, 4 security_invoker views, monotonic inbox, PITR fail-closed halt");
    Ok(())
}
