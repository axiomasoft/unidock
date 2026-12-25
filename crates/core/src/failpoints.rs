//! Zero-dependency failpoint registry matching the 12 deterministic fault injection hooks
//! (`failpoints` Cargo feature; compiles to a zero-cost no-op in production builds).

pub const ALL_FAILPOINTS: &[&str] = &[
    "coord::after_arm_before_send",
    "coord::after_send_before_observe",
    "coord::before_ingest_stage",
    "coord::after_ingest_stage_before_receive",
    "coord::after_receive_before_ack",
    "storage::before_anchor_fsync",
    "storage::after_anchor_rename",
    "storage::before_blob_unlink",
    "pg::after_commit_before_reply",
    "pg::before_outbox_insert",
    "delivery::after_sink_commit_before_ack",
    "pitr::timeline_fork_detected",
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FailAction {
    Off,
    ReturnErr(&'static str),
    Panic(&'static str),
    Abort,
}

#[cfg(feature = "failpoints")]
mod active {
    use super::FailAction;
    use std::collections::BTreeMap;
    use std::sync::{Mutex, OnceLock};

    fn registry() -> &'static Mutex<BTreeMap<String, FailAction>> {
        static REG: OnceLock<Mutex<BTreeMap<String, FailAction>>> = OnceLock::new();
        REG.get_or_init(|| Mutex::new(BTreeMap::new()))
    }

    pub fn cfg(name: &str, action: FailAction) {
        registry()
            .lock()
            .expect("failpoint mutex")
            .insert(name.to_owned(), action);
    }

    pub fn remove(name: &str) {
        registry().lock().expect("failpoint mutex").remove(name);
    }

    pub fn clear() {
        registry().lock().expect("failpoint mutex").clear();
    }

    pub fn get(name: &str) -> FailAction {
        registry()
            .lock()
            .expect("failpoint mutex")
            .get(name)
            .copied()
            .unwrap_or(FailAction::Off)
    }

    pub fn eval(name: &str) -> Result<(), &'static str> {
        match get(name) {
            FailAction::Off => Ok(()),
            FailAction::ReturnErr(msg) => Err(msg),
            FailAction::Panic(msg) => panic!("failpoint {name}: {msg}"),
            FailAction::Abort => std::process::abort(),
        }
    }
}

#[cfg(feature = "failpoints")]
pub use active::{cfg, clear, eval, get, remove};

#[cfg(not(feature = "failpoints"))]
pub fn cfg(_name: &str, _action: FailAction) {}
#[cfg(not(feature = "failpoints"))]
pub fn remove(_name: &str) {}
#[cfg(not(feature = "failpoints"))]
pub fn clear() {}
#[cfg(not(feature = "failpoints"))]
pub fn get(_name: &str) -> FailAction {
    FailAction::Off
}
#[cfg(not(feature = "failpoints"))]
pub fn eval(_name: &str) -> Result<(), &'static str> {
    Ok(())
}

/// Evaluates a named failpoint when feature `failpoints` is enabled; no-op otherwise.
#[macro_export]
macro_rules! fail_point {
    ($name:expr) => {{
        #[cfg(feature = "failpoints")]
        {
            if let Err(msg) = $crate::failpoints::eval($name) {
                return Err(anyhow::anyhow!("failpoint {}: {msg}", $name));
            }
        }
    }};
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn registry_contains_twelve_unique_failpoints() {
        assert_eq!(ALL_FAILPOINTS.len(), 12);
        let uniq: std::collections::BTreeSet<&str> = ALL_FAILPOINTS.iter().copied().collect();
        assert_eq!(uniq.len(), 12);
        assert!(uniq.contains("coord::after_arm_before_send"));
        assert!(uniq.contains("coord::after_send_before_observe"));
    }

    #[cfg(feature = "failpoints")]
    #[test]
    fn failpoint_returns_error_and_clears() {
        cfg("coord::before_ingest_stage", FailAction::ReturnErr("boom"));
        assert_eq!(eval("coord::before_ingest_stage"), Err("boom"));
        remove("coord::before_ingest_stage");
        assert_eq!(eval("coord::before_ingest_stage"), Ok(()));
    }
}
