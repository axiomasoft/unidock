//! Host/queue pressure sampling and LoadShedder snapshot persistence for `observability/1`.
use anyhow::Result;
use serde_json::{Value, json};
use sqlx::{PgConnection, query_scalar};
use std::{fs, io::Write, path::Path};
use unidock_core::hardening::{Pressure, ShedderSnapshot};

pub const QUEUE_PRESSURE_LIMIT: u64 = 128;
pub const SHEDDER_STATE_PATH: &str = "/journal/load_shedder.json";

pub fn fs_usage_pair(path: &Path) -> Option<(u64, u64)> {
    use std::ffi::CString;
    use std::os::unix::ffi::OsStrExt;
    let c_path = CString::new(path.as_os_str().as_bytes()).ok()?;
    let mut stat: libc::statvfs = unsafe { std::mem::zeroed() };
    let rc = unsafe { libc::statvfs(c_path.as_ptr(), &mut stat) };
    if rc != 0 {
        return None;
    }
    let frsize = stat.f_frsize;
    let total = stat.f_blocks.saturating_mul(frsize);
    let free = stat.f_bfree.saturating_mul(frsize);
    let used = total.saturating_sub(free);
    Some((used, total))
}

pub fn cgroup_memory_pair() -> Option<(u64, u64)> {
    let current = fs::read_to_string("/sys/fs/cgroup/memory.current")
        .ok()?
        .trim()
        .parse::<u64>()
        .ok()?;
    let raw_max = fs::read_to_string("/sys/fs/cgroup/memory.max").ok()?;
    let max_trimmed = raw_max.trim();
    if max_trimmed == "max" {
        return None;
    }
    let limit = max_trimmed.parse::<u64>().ok()?;
    Some((current, limit))
}

pub async fn sample_pressure(db: &mut PgConnection) -> Result<Pressure> {
    let pending: i64 = query_scalar("SELECT count(*)::bigint FROM pending_read")
        .fetch_one(db)
        .await?;
    Ok(pressure_for_pending(pending.max(0) as u64))
}

pub fn pressure_for_pending(pending: u64) -> Pressure {
    let (disk_used, disk_total) = fs_usage_pair(Path::new("/originals")).unwrap_or((0, 0));
    let (mem_used, mem_limit) = cgroup_memory_pair().unwrap_or((0, 0));
    Pressure::from_counts(
        pending,
        QUEUE_PRESSURE_LIMIT,
        disk_used,
        disk_total,
        mem_used,
        mem_limit,
    )
}

pub fn persist_shedder(path: &Path, snap: &ShedderSnapshot) {
    write_json_atomic(path, snap);
}

pub(super) fn write_json_atomic(path: &Path, snap: &impl serde::Serialize) {
    use std::os::unix::fs::OpenOptionsExt;
    use std::sync::atomic::{AtomicU64, Ordering};
    static TMP_SEQ: AtomicU64 = AtomicU64::new(0);

    let Some(parent) = path.parent() else {
        return;
    };
    let Ok(payload) = serde_json::to_vec(snap) else {
        return;
    };
    let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
    let tmp = parent.join(format!(
        ".{}.tmp.{}.{seq}",
        path.file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("snapshot"),
        std::process::id()
    ));
    let write_res = (|| -> std::io::Result<()> {
        let mut f = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&tmp)?;
        f.write_all(&payload)?;
        f.sync_all()?;
        drop(f);
        fs::rename(&tmp, path)?;
        let _ = fs::File::open(parent).and_then(|d| d.sync_all());
        Ok(())
    })();
    if write_res.is_err() {
        let _ = fs::remove_file(&tmp);
    }
}

pub fn load_shedder(path: &Path) -> Option<ShedderSnapshot> {
    let raw = fs::read(path).ok()?;
    serde_json::from_slice(&raw).ok()
}

pub fn attach_shedder_metrics(out: &mut Value, snap: &ShedderSnapshot) {
    out["load_shedder"] = json!(snap);
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;
    use unidock_core::hardening::LoadShedder;

    #[test]
    fn persist_shedder_is_safe_under_concurrent_threads() {
        let dir = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../target")
            .join(format!("test-pressure-{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);
        let path = Arc::new(dir.join("load_shedder.json"));
        let mut handles = Vec::new();
        for _ in 0..8 {
            let p = Arc::clone(&path);
            handles.push(std::thread::spawn(move || {
                let snap = LoadShedder::new().snapshot(Pressure::new(0.1, 0.1, 0.1));
                for _ in 0..10 {
                    persist_shedder(&p, &snap);
                }
            }));
        }
        for h in handles {
            h.join().unwrap();
        }
        assert!(load_shedder(&path).is_some());
        let _ = fs::remove_dir_all(&dir);
    }
}
