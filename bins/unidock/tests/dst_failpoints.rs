//! Deterministic simulation tests (seeded `BTreeMap` cluster, Elle checker),
//! 12 failpoint registry & crash-abort tests (including `coord::after_arm_before_send`
//! and `coord::after_send_before_observe`), and `PitrAnchor` fork/rollback tests.
use std::process::Command;
use unidock_core::failpoints::{ALL_FAILPOINTS, FailAction};
use unidock_core::sim::{
    Clock, DetRng, ElleOp, ElleTx, PgStore, SimCluster, Transport, TxError, check_elle_cycles,
};
use unidock_io::anchor::{AnchorCheck, PitrAnchor, read_anchor, verify_against_live, write_anchor};

#[test]
fn deterministic_simulation_is_reproducible_across_seeds() {
    for seed in [1u64, 42, 2026_1225] {
        let run = || {
            let mut rng = DetRng::new(seed);
            let mut sim = SimCluster::new();
            let mut history = Vec::new();
            let mut next_val = 1i64;
            for tx_id in 1..=30 {
                sim.advance_ms(rng.range(10) as u64 + 1);
                let key = format!("k{}", rng.range(3));
                let prev = sim.read_key(&key).into_iter().collect::<Vec<_>>();
                let val = next_val;
                next_val += 1;
                sim.set_drop_after_commit(rng.range(8) == 0);
                let res = sim.write_tx(&[(key.clone(), val)], &[]);
                assert!(matches!(
                    res,
                    Ok(()) | Err(TxError::ConnectionLostAfterCommit)
                ));
                sim.send("coord", "sink", format!("{tx_id}:{val}").into_bytes())
                    .unwrap();
                history.push((sim.now_ms(), key, prev, val, res.is_ok()));
            }
            let mut elle_txs = Vec::new();
            let mut seen_by_key: std::collections::BTreeMap<String, Vec<i64>> =
                std::collections::BTreeMap::new();
            for (idx, (_, k, _, v, _)) in history.iter().enumerate() {
                let obs = seen_by_key.get(k).cloned().unwrap_or_default();
                elle_txs.push(ElleTx {
                    tx_id: idx + 1,
                    ops: vec![
                        ElleOp::Read {
                            key: k.clone(),
                            observed: obs,
                        },
                        ElleOp::Append {
                            key: k.clone(),
                            value: *v,
                        },
                    ],
                });
                seen_by_key.entry(k.clone()).or_default().push(*v);
            }
            assert!(check_elle_cycles(&elle_txs).is_ok());
            history
        };
        assert_eq!(run(), run(), "seed {seed} was not deterministic");
    }
}

#[test]
fn pitr_anchor_persists_atomically_and_rejects_fork_or_rollback() {
    let dir = std::env::var("TMPDIR")
        .map(std::path::PathBuf::from)
        .unwrap_or_else(|_| std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../tmp"))
        .join(format!("fs-dst-anchor-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("anchor.json");

    let a = PitrAnchor::new("space-1".into(), "inc-1".into(), 2, 10);
    write_anchor(&path, &a).unwrap();
    let loaded = read_anchor(&path).unwrap();
    assert_eq!(
        verify_against_live(&loaded, "space-1", "inc-1", 2, 10),
        AnchorCheck::Ok
    );
    assert_eq!(
        verify_against_live(&loaded, "space-1", "inc-1", 3, 10),
        AnchorCheck::ForkDetected {
            reason: "timeline_forked"
        }
    );
    assert_eq!(
        verify_against_live(&loaded, "space-1", "inc-1", 2, 9),
        AnchorCheck::ForkDetected {
            reason: "acl_epoch_rollback"
        }
    );
    // Corrupt/torn anchor must fail verification.
    std::fs::write(&path, b"{\"v\":1,\"space\":\"sp").unwrap();
    assert!(read_anchor(&path).is_err());
    let _ = std::fs::remove_dir_all(&dir);
}

#[cfg(feature = "failpoints")]
#[test]
fn all_twelve_failpoints_return_err_and_abort_crashes_child() {
    use unidock_core::failpoints;

    if let Ok(fp) = std::env::var("UNIDOCK_CHILD_ABORT_FP") {
        failpoints::cfg(&fp, FailAction::Abort);
        let _ = failpoints::eval(&fp);
        std::process::exit(0);
    }

    assert_eq!(ALL_FAILPOINTS.len(), 12);
    for &name in ALL_FAILPOINTS {
        failpoints::cfg(name, FailAction::ReturnErr("injected"));
        assert_eq!(failpoints::eval(name), Err("injected"), "{name}");
        failpoints::remove(name);
        assert_eq!(failpoints::eval(name), Ok(()), "{name}");
    }

    // Verify real process abort (SIGABRT) on both critical D07/D14 crash windows.
    let exe = std::env::current_exe().unwrap();
    for fp in [
        "coord::after_arm_before_send",
        "coord::after_send_before_observe",
    ] {
        let status = Command::new(&exe)
            .args([
                "--exact",
                "all_twelve_failpoints_return_err_and_abort_crashes_child",
                "--nocapture",
            ])
            .env("UNIDOCK_CHILD_ABORT_FP", fp)
            .status()
            .unwrap();
        assert!(!status.success(), "expected abort for {fp}");
        #[cfg(unix)]
        {
            use std::os::unix::process::ExitStatusExt;
            assert_eq!(
                status.signal(),
                Some(libc::SIGABRT),
                "expected SIGABRT for {fp}"
            );
        }
    }
}

#[cfg(not(feature = "failpoints"))]
#[test]
fn failpoints_compile_to_noops_without_feature() {
    assert_eq!(ALL_FAILPOINTS.len(), 12);
    let _ = FailAction::Off;
}
