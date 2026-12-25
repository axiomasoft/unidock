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
    let (disk_used, disk_total) = fs_usage_pair(Path::new("/originals")).unwrap_or((0, 0));
    let (mem_used, mem_limit) = cgroup_memory_pair().unwrap_or((0, 0));
    Ok(Pressure::from_counts(
        pending.max(0) as u64,
        QUEUE_PRESSURE_LIMIT,
        disk_used,
        disk_total,
        mem_used,
        mem_limit,
    ))
}

pub fn persist_shedder(path: &Path, snap: &ShedderSnapshot) {
    let Some(parent) = path.parent() else {
        return;
    };
    let Ok(payload) = serde_json::to_vec(snap) else {
        return;
    };
    let tmp = parent.join(format!(
        ".{}.tmp.{}",
        path.file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("shedder"),
        std::process::id()
    ));
    let write_res = (|| -> std::io::Result<()> {
        let mut f = fs::File::create(&tmp)?;
        f.write_all(&payload)?;
        f.sync_all()?;
        fs::rename(&tmp, path)?;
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
