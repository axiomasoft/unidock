//! Queue health is independent of the readiness checks for serving reads.
use crate::pressure::write_json_atomic;
use anyhow::Result;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::PgConnection;
use std::{
    fs,
    path::Path,
    time::{SystemTime, UNIX_EPOCH},
};

pub const PROGRESS_STATE_PATH: &str = "/journal/queue_progress.json";

#[derive(Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct QueueProgressState {
    pub consecutive_queue_failures: u64,
    pub deferred_revisions: usize,
    pub updated_at_epoch_s: u64,
}

impl QueueProgressState {
    pub fn record(&mut self, result: &Result<bool>, deferred_revisions: usize) {
        match result {
            Ok(true) => self.consecutive_queue_failures = 0,
            Ok(false) => {}
            Err(_) => {
                self.consecutive_queue_failures = self.consecutive_queue_failures.saturating_add(1);
            }
        }
        self.deferred_revisions = deferred_revisions;
        self.updated_at_epoch_s = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_secs();
    }
}

pub fn persist_progress(path: &Path, state: &QueueProgressState) {
    write_json_atomic(path, state);
}

pub fn load_progress(path: &Path) -> Option<QueueProgressState> {
    serde_json::from_slice(&fs::read(path).ok()?).ok()
}

pub struct ProgressPolicy {
    pub max_pending_age_s: f64,
    pub max_consecutive_failures: u64,
}

impl Default for ProgressPolicy {
    fn default() -> Self {
        Self {
            max_pending_age_s: 300.0,
            max_consecutive_failures: 3,
        }
    }
}

pub fn evaluate_progress(
    obs: &Value,
    state: Option<&QueueProgressState>,
    policy: ProgressPolicy,
) -> Value {
    let failures = state.map_or(0, |s| s.consecutive_queue_failures);
    let mut reasons = Vec::new();
    if obs["stale_building_count"].as_u64().unwrap_or_default() > 0 {
        reasons.push("stale_building");
    }
    if failures >= policy.max_consecutive_failures {
        reasons.push("consecutive_failures");
    }
    if obs["oldest_pending_age_s"]
        .as_f64()
        .is_some_and(|age| age > policy.max_pending_age_s)
    {
        reasons.push("pending_age_exceeded");
    }
    if obs["lost_replicas"].as_u64().unwrap_or_default() > 0 {
        reasons.push("lost_replicas");
    }
    json!({
        "schema": "progress/1",
        "ok": reasons.is_empty(),
        "stalled_reasons": reasons,
        "oldest_pending_age_s": obs["oldest_pending_age_s"],
        "last_sealed_at": obs["last_sealed_at"],
        "seconds_since_last_seal": obs["seconds_since_last_seal"],
        "stale_building_count": obs["stale_building_count"],
        "consecutive_queue_failures": failures,
        "deferred_revisions": state.map_or(0, |s| s.deferred_revisions),
        "pending_count": obs["pending_count"],
        "lost_replicas": obs["lost_replicas"],
    })
}

pub async fn report(db: &mut PgConnection, space: &str) -> Result<Value> {
    let obs = unidock_pg::queue::observability(db).await?;
    let state = load_progress(Path::new(PROGRESS_STATE_PATH));
    let mut out = evaluate_progress(&obs, state.as_ref(), ProgressPolicy::default());
    out["space"] = json!(space);
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    fn healthy() -> Value {
        json!({
            "pending_count": 0, "oldest_pending_age_s": null,
            "last_sealed_at": null, "seconds_since_last_seal": null,
            "stale_building_count": 0, "lost_replicas": 0
        })
    }

    fn assert_stalled(obs: &Value, state: Option<&QueueProgressState>, reason: &str) {
        let out = evaluate_progress(obs, state, ProgressPolicy::default());
        assert_eq!(out["ok"], false);
        assert_eq!(out["stalled_reasons"], json!([reason]));
    }

    #[test]
    fn empty_queue_needs_no_previous_seal_or_journal_snapshot() {
        let out = evaluate_progress(&healthy(), None, ProgressPolicy::default());
        assert_eq!(out["schema"], "progress/1");
        assert_eq!(out["ok"], true);
        assert_eq!(out["stalled_reasons"], json!([]));
        assert_eq!(out["consecutive_queue_failures"], 0);
        assert_eq!(out["deferred_revisions"], 0);
        assert!(out["oldest_pending_age_s"].is_null());
        assert!(out["last_sealed_at"].is_null());
        assert!(out["seconds_since_last_seal"].is_null());
    }

    #[test]
    fn stale_building_stalls_even_without_pending_reads() {
        let mut obs = healthy();
        obs["stale_building_count"] = json!(1);
        assert_stalled(&obs, None, "stale_building");
    }

    #[test]
    fn idle_polls_preserve_failures_until_a_successful_build() {
        let mut state = QueueProgressState::default();
        for _ in 0..2 {
            state.record(&Err(anyhow::anyhow!("failed")), 1);
        }
        let out = evaluate_progress(&healthy(), Some(&state), ProgressPolicy::default());
        assert_eq!(out["ok"], true);
        assert_eq!(out["deferred_revisions"], 1);
        state.record(&Ok(false), 0);
        state.record(&Err(anyhow::anyhow!("failed")), 0);
        assert_stalled(&healthy(), Some(&state), "consecutive_failures");
        state.record(&Ok(true), 0);
        assert_eq!(state.consecutive_queue_failures, 0);
        assert_eq!(state.deferred_revisions, 0);
        assert!(state.updated_at_epoch_s > 0);
    }

    #[test]
    fn pending_age_must_exceed_the_limit() {
        let mut obs = healthy();
        obs["pending_count"] = json!(1);
        obs["oldest_pending_age_s"] = json!(300.0);
        assert_eq!(
            evaluate_progress(&obs, None, ProgressPolicy::default())["ok"],
            true
        );
        obs["oldest_pending_age_s"] = json!(300.1);
        assert_stalled(&obs, None, "pending_age_exceeded");
    }

    #[test]
    fn lost_replica_stalls_even_when_the_queue_is_empty() {
        let mut obs = healthy();
        obs["lost_replicas"] = json!(1);
        assert_stalled(&obs, None, "lost_replicas");
    }

    #[test]
    fn atomic_replace_preserves_the_previous_snapshot_for_open_readers() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("queue_progress.json");
        assert!(load_progress(&path).is_none());
        let first = QueueProgressState::default();
        persist_progress(&path, &first);
        let reader = fs::File::open(&path)?;
        let mut next = QueueProgressState::default();
        next.record(&Err(anyhow::anyhow!("failed")), 1);
        persist_progress(&path, &next);
        assert_eq!(
            serde_json::from_reader::<_, QueueProgressState>(reader)?,
            first
        );
        assert_eq!(load_progress(&path), Some(next));
        assert_eq!(fs::metadata(&path)?.permissions().mode() & 0o777, 0o600);
        assert_eq!(fs::read_dir(dir.path())?.count(), 1);
        Ok(())
    }
}
