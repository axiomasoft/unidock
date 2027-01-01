//! Host/queue pressure sampling and LoadShedder snapshot persistence for `observability/1`.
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

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Memory {
    Limited { working: u64, limit: u64 },
    Unlimited,
    Unknown,
}

impl Memory {
    fn parse(current: &str, max: &str, stat: &str) -> Self {
        if max.trim() == "max" {
            return Self::Unlimited;
        }
        let inactive = stat.lines().find_map(|line| {
            let mut fields = line.split_whitespace();
            (fields.next()? == "inactive_file").then_some(())?;
            fields.next()?.parse::<u64>().ok()
        });
        match (
            current.trim().parse::<u64>(),
            max.trim().parse::<u64>(),
            inactive,
        ) {
            (Ok(used), Ok(limit), Some(cache)) if limit > 0 => Self::Limited {
                working: used.saturating_sub(cache),
                limit,
            },
            _ => Self::Unknown,
        }
    }

    fn read(root: &Path) -> Self {
        let read = |file: &str| fs::read_to_string(root.join(file)).unwrap_or_default();
        Self::parse(
            &read("memory.current"),
            &read("memory.max"),
            &read("memory.stat"),
        )
    }
}

pub struct Sample {
    pending: u64,
    disk: Option<(u64, u64)>,
    memory: Memory,
}

impl Sample {
    pub fn live(pending: u64) -> Self {
        Self {
            pending,
            disk: fs_usage_pair(Path::new("/originals")).filter(|(_, total)| *total > 0),
            memory: Memory::read(Path::new("/sys/fs/cgroup")),
        }
    }

    pub fn admission(&self) -> Pressure {
        // A missing measurement must not be interpreted as free capacity.
        let saturated = (1, 1);
        let (used, total) = self.disk.unwrap_or(saturated);
        let (working, limit) = match self.memory {
            Memory::Limited { working, limit } => (working, limit),
            Memory::Unlimited => (0, 0),
            Memory::Unknown => saturated,
        };
        Pressure::from_counts(
            self.pending,
            QUEUE_PRESSURE_LIMIT,
            used,
            total,
            working,
            limit,
        )
    }

    pub fn report(&self) -> Value {
        let memory = match self.memory {
            Memory::Limited { working, limit } => {
                json!({"status":"limited","working_bytes":working,"limit_bytes":limit})
            }
            Memory::Unlimited => json!({"status":"unlimited"}),
            Memory::Unknown => json!({"status":"unknown"}),
        };
        let disk = match self.disk {
            Some((used, total)) => {
                json!({"status":"measured","used_bytes":used,"total_bytes":total})
            }
            None => json!({"status":"unknown"}),
        };
        json!({"disk":disk, "memory":memory})
    }
}

pub async fn sample_pressure(db: &mut PgConnection) -> Pressure {
    let pending = query_scalar("SELECT count(*)::bigint FROM pending_read")
        .fetch_one(db)
        .await;
    queue_pressure(pending)
}

fn queue_pressure(pending: sqlx::Result<i64>) -> Pressure {
    if let Some(count) = pending.ok().and_then(|n| u64::try_from(n).ok()) {
        return Sample::live(count).admission();
    }
    // Drain ignores queue length, so saturate resource pressure too. P0 remains live.
    eprintln!("pressure unavailable reason=pending_read");
    Pressure::new(1.0, 1.0, 1.0)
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

#[cfg(test)]
mod resource_tests {
    use super::*;

    #[test]
    fn failed_pending_query_preserves_only_control_plane() {
        use unidock_core::hardening::{LoadShedder, Priority};
        let pressure = queue_pressure(Err(sqlx::Error::PoolTimedOut));
        let mut shedder = LoadShedder::new();
        assert!(shedder.admit(Priority::P0, pressure).is_ok());
        assert!(shedder.admit(Priority::P1, pressure).is_err());
        assert!(shedder.admit_drain(Priority::P2, pressure).is_err());
        assert!(shedder.admit(Priority::P3, pressure).is_err());
    }

    #[test]
    fn memory_counts_active_pages_without_inactive_cache() {
        let reading = Memory::parse("900\n", "1000\n", "file 850\ninactive_file 800\n");
        assert_eq!(
            reading,
            Memory::Limited {
                working: 100,
                limit: 1000
            }
        );
        let sample = Sample {
            pending: 128,
            disk: Some((1, 100)),
            memory: reading,
        };
        let pressure = sample.admission();
        assert_eq!(pressure.queue_ratio, 1.0);
        assert!(pressure.resource_ratio() < 0.8);
        assert_eq!(sample.report()["memory"]["working_bytes"], 100);
    }

    #[test]
    fn missing_metrics_do_not_disable_resource_limits() {
        for reading in [
            Memory::parse("900", "1000", "file 100"),
            Memory::parse("900", "0", "inactive_file 800"),
            Memory::parse("bad", "1000", "inactive_file 800"),
            Memory::parse("900", "1000", "inactive_file bad"),
        ] {
            assert_eq!(reading, Memory::Unknown);
            let sample = Sample {
                pending: 0,
                disk: None,
                memory: reading,
            };
            assert_eq!(sample.admission().resource_ratio(), 1.0);
            assert_eq!(sample.report()["memory"]["status"], "unknown");
            assert_eq!(sample.report()["disk"]["status"], "unknown");
        }
        let memory = Memory::parse("900", "max", "inactive_file 800");
        assert_eq!(memory, Memory::Unlimited);
        let sample = Sample {
            pending: 0,
            disk: Some((0, 10)),
            memory,
        };
        assert_eq!(sample.report()["memory"]["status"], "unlimited");
        assert_eq!(sample.admission().resource_ratio(), 0.0);
    }
}
