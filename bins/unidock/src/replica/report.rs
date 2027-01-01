use super::Scan;
use crate::pressure::write_json_atomic;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    fs,
    path::Path,
    time::{SystemTime, UNIX_EPOCH},
};

pub const SCAN_FILE: &str = "originals_scan.json";

#[derive(Default, Deserialize, Serialize)]
pub struct ScanReport {
    successful_at: Option<u64>,
    last_attempt_ok: Option<bool>,
    checked: Option<u64>,
    missing: Option<u64>,
}

fn now() -> Option<u64> {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .ok()
        .map(|time| time.as_secs())
}

impl ScanReport {
    pub fn load(path: &Path) -> Self {
        fs::read(path)
            .ok()
            .and_then(|b| serde_json::from_slice(&b).ok())
            .unwrap_or_default()
    }

    /// False means shutdown interrupted a pass. Keep the complete report intact.
    pub async fn run(
        &mut self,
        db: &mut sqlx::PgConnection,
        root: &Path,
        path: &Path,
        cancelled: impl FnMut() -> bool,
    ) -> anyhow::Result<bool> {
        let Some(pass) = super::scan(db, root, false, cancelled).await? else {
            return Ok(false);
        };
        self.record(path, Some(pass));
        Ok(true)
    }

    pub fn record(&mut self, path: &Path, scan: Option<Scan>) {
        self.last_attempt_ok = Some(scan.is_some());
        if let Some(scan) = scan {
            self.successful_at = now();
            self.checked = Some(scan.checked);
            self.missing = Some(scan.missing);
        }
        write_json_atomic(path, self);
    }

    pub fn metrics(&self) -> Value {
        let age = self.successful_at.and_then(|ts| now()?.checked_sub(ts));
        json!({"age_s": age, "last_attempt_ok": self.last_attempt_ok,
            "checked": self.checked, "missing": self.missing})
    }
}
