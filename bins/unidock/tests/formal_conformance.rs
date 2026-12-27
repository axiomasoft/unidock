//! ITF trace replayer (`quint-connect` style conformance) verifying all 7 safety invariants
//! and transition monotonicity against `specs/itf/core_safety_traces.json`.
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};

fn assert_all_seven_invariants(
    state: &Value,
    prev_fences: &BTreeMap<String, i64>,
) -> BTreeMap<String, i64> {
    let job_state = state["jobState"].as_object().expect("jobState");
    let job_fence = state["jobFence"].as_object().expect("jobFence");
    let max_fence = state["maxObservedFence"]
        .as_object()
        .expect("maxObservedFence");
    let attempt_state = state["attemptState"].as_object().expect("attemptState");
    let charges = state["externalCharges"]
        .as_object()
        .expect("externalCharges");

    let mut cur_fences = BTreeMap::new();
    for (j, js) in job_state {
        let charge = charges[j].as_i64().expect("charge");
        let astate = attempt_state[j].as_str().expect("attemptState");
        let jstate = js.as_str().expect("jobState");
        // 1. NoDoubleExternalCharge
        assert!(charge <= 1, "double charge on {j}: {charge}");
        assert!(
            !(astate == "armed" && jstate == "ready"),
            "reap after arm on {j}"
        );

        // 7. FenceMonotonicity
        let f = job_fence[j].as_i64().expect("fence");
        let mf = max_fence[j].as_i64().expect("maxObservedFence");
        assert!(
            f >= mf,
            "fence regressed below maxObserved on {j}: {f} < {mf}"
        );
        if let Some(&prev) = prev_fences.get(j) {
            assert!(
                f >= prev,
                "fence regressed across transition on {j}: {f} < {prev}"
            );
        }
        cur_fences.insert(j.clone(), f);
    }

    // 2. NoReadAfterRevokeEpoch
    for ev in state["readEvents"].as_array().expect("readEvents") {
        let read_ep = ev["readEpoch"].as_i64().expect("readEpoch");
        let rev_ep = ev["revokeEpoch"].as_i64().expect("revokeEpoch");
        assert!(read_ep < rev_ep, "read after revoke epoch: {ev}");
    }

    // 3. NoSilentHeadSwap
    for h in state["headHistory"].as_array().expect("headHistory") {
        assert_eq!(
            h["promotedEvent"].as_bool(),
            Some(true),
            "silent head swap: {h}"
        );
    }

    // 4. NoEventLossBeforeAck
    let delivered: BTreeSet<&str> = state["delivered"]
        .as_array()
        .expect("delivered")
        .iter()
        .map(|v| v.as_str().unwrap())
        .collect();
    let acked: BTreeSet<&str> = state["acked"]
        .as_array()
        .expect("acked")
        .iter()
        .map(|v| v.as_str().unwrap())
        .collect();
    for ev in state["outbox"].as_array().expect("outbox") {
        let eid = ev.as_str().expect("eid");
        if acked.contains(eid) {
            assert!(delivered.contains(eid), "acked before delivered: {eid}");
        }
    }

    // 5. NoLeakageOnPartialInfluence
    let exposed = state["exposedOutputs"].as_array().expect("exposedOutputs");
    for f in state["findings"].as_array().expect("findings") {
        if f["partialInfluence"].as_bool() == Some(true) {
            let snap = f["snap"].as_str().unwrap();
            assert!(
                exposed.iter().all(|o| o["snap"].as_str() != Some(snap)),
                "leakage on partial influence for {snap}"
            );
        }
    }

    // 6. HoldAlwaysBlocksDelete
    let holds = state["holds"].as_object().expect("holds");
    let replicas = state["replicas"].as_object().expect("replicas");
    for (b, cnt) in holds {
        if cnt.as_i64().unwrap() > 0 {
            let rstate = replicas[b].as_str().unwrap();
            assert!(
                rstate != "retiring" && rstate != "removed",
                "hold failed to block delete on {b}: {rstate}"
            );
        }
    }

    cur_fences
}

#[test]
fn itf_traces_satisfy_all_seven_safety_invariants() {
    let raw = include_str!("../../../specs/itf/core_safety_traces.json");
    let doc: Value = serde_json::from_str(raw).expect("valid ITF json");
    let traces = doc["traces"].as_array().expect("traces");
    assert!(!traces.is_empty());

    let mut saw_read_event = false;
    let mut saw_finding_with_unrelated_exposed = false;
    for trace in traces {
        let name = trace["name"].as_str().unwrap();
        let states = trace["states"].as_array().expect("states");
        let mut prev_fences = BTreeMap::new();
        for (idx, st) in states.iter().enumerate() {
            prev_fences = assert_all_seven_invariants(st, &prev_fences);
            if !st["readEvents"].as_array().unwrap().is_empty() {
                saw_read_event = true;
            }
            if !st["findings"].as_array().unwrap().is_empty()
                && !st["exposedOutputs"].as_array().unwrap().is_empty()
            {
                saw_finding_with_unrelated_exposed = true;
            }
            let _ = (name, idx);
        }
    }
    assert!(saw_read_event, "NoReadAfterRevokeEpoch must be non-vacuous");
    assert!(
        saw_finding_with_unrelated_exposed,
        "NoLeakageOnPartialInfluence must be non-vacuous"
    );
}

#[test]
#[should_panic(expected = "hold failed to block delete")]
fn invariant_checker_rejects_retiring_held_blob() {
    let bad = serde_json::json!({
        "jobState": {"j1": "ready"},
        "jobFence": {"j1": 1},
        "maxObservedFence": {"j1": 1},
        "attemptState": {"j1": "not_sent"},
        "externalCharges": {"j1": 0},
        "readEvents": [],
        "headHistory": [],
        "outbox": [],
        "delivered": [],
        "acked": [],
        "findings": [],
        "exposedOutputs": [],
        "holds": {"b1": 1},
        "replicas": {"b1": "retiring"}
    });
    assert_all_seven_invariants(&bad, &BTreeMap::new());
}

#[test]
#[should_panic(expected = "read after revoke epoch")]
fn invariant_checker_rejects_read_after_revoke_epoch() {
    let bad = serde_json::json!({
        "jobState": {"j1": "ready"},
        "jobFence": {"j1": 1},
        "maxObservedFence": {"j1": 1},
        "attemptState": {"j1": "not_sent"},
        "externalCharges": {"j1": 0},
        "readEvents": [{"rev": "r1", "readEpoch": 2, "revokeEpoch": 2}],
        "headHistory": [],
        "outbox": [],
        "delivered": [],
        "acked": [],
        "findings": [],
        "exposedOutputs": [],
        "holds": {"b1": 0},
        "replicas": {"b1": "held"}
    });
    assert_all_seven_invariants(&bad, &BTreeMap::new());
}

#[test]
#[should_panic(expected = "leakage on partial influence")]
fn invariant_checker_rejects_leakage_on_partial_influence() {
    let bad = serde_json::json!({
        "jobState": {"j1": "ready"},
        "jobFence": {"j1": 1},
        "maxObservedFence": {"j1": 1},
        "attemptState": {"j1": "not_sent"},
        "externalCharges": {"j1": 0},
        "readEvents": [],
        "headHistory": [],
        "outbox": [],
        "delivered": [],
        "acked": [],
        "findings": [{"snap": "s1", "node": "*", "partialInfluence": true}],
        "exposedOutputs": [{"snap": "s1", "node": "n1"}],
        "holds": {"b1": 0},
        "replicas": {"b1": "held"}
    });
    assert_all_seven_invariants(&bad, &BTreeMap::new());
}
