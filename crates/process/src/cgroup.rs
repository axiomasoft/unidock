//! `cgroup v2` resource isolation with `cgroup.kill` tree termination and process-group fallback.
use std::{
    fs,
    path::{Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
};

static COUNTER: AtomicU64 = AtomicU64::new(0);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CgroupLimits {
    pub memory_max: u64,
    pub pids_max: u32,
    pub cpu_max_us: Option<(u64, u64)>,
}

impl Default for CgroupLimits {
    fn default() -> Self {
        Self {
            memory_max: fasynthes_model::RSS,
            pids_max: 32,
            cpu_max_us: Some((30_000_000, 100_000)),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CgroupMode {
    V2 { path: PathBuf },
    ProcessGroupFallback { pgid: i32 },
}

/// Owns either a delegated `cgroup v2` leaf directory or a fallback POSIX process group.
pub struct CgroupGuard {
    mode: CgroupMode,
    killed: bool,
}

impl CgroupGuard {
    /// Attempts to attach `pid` to a new leaf under `FS_CGROUP_ROOT` (if writable with
    /// `cgroup.controllers`), otherwise falls back to killing its process group.
    pub fn attach(pid: u32, limits: CgroupLimits) -> Self {
        if let Some(root) = detect_cgroup_v2_root()
            && let Ok(path) = try_create_and_attach(&root, pid, limits)
        {
            return Self {
                mode: CgroupMode::V2 { path },
                killed: false,
            };
        }
        Self {
            mode: CgroupMode::ProcessGroupFallback { pgid: pid as i32 },
            killed: false,
        }
    }

    pub fn mode(&self) -> &CgroupMode {
        &self.mode
    }

    pub fn kill_tree(&mut self) {
        if self.killed {
            return;
        }
        self.killed = true;
        match &self.mode {
            CgroupMode::V2 { path } => {
                let _ = fs::write(path.join("cgroup.kill"), b"1\n");
                let _ = fs::remove_dir(path);
            }
            CgroupMode::ProcessGroupFallback { pgid } => {
                if *pgid > 0 {
                    unsafe {
                        libc::killpg(*pgid, libc::SIGKILL);
                    }
                }
            }
        }
    }
}

impl Drop for CgroupGuard {
    fn drop(&mut self) {
        self.kill_tree();
    }
}

fn detect_cgroup_v2_root() -> Option<PathBuf> {
    if let Ok(explicit) = std::env::var("FS_CGROUP_ROOT")
        && !explicit.is_empty()
    {
        let p = PathBuf::from(explicit);
        if p.is_dir() && p.join("cgroup.controllers").is_file() {
            return Some(p);
        }
        return None;
    }
    let default = PathBuf::from("/sys/fs/cgroup");
    if default.is_dir() && default.join("cgroup.controllers").is_file() {
        return Some(default);
    }
    None
}

fn try_create_and_attach(root: &Path, pid: u32, limits: CgroupLimits) -> std::io::Result<PathBuf> {
    let seq = COUNTER.fetch_add(1, Ordering::Relaxed);
    let leaf = root.join(format!("fasynthes-{}-{seq}", std::process::id()));
    fs::create_dir(&leaf)?;
    let write_all = || -> std::io::Result<()> {
        fs::write(leaf.join("memory.max"), limits.memory_max.to_string())?;
        fs::write(leaf.join("pids.max"), limits.pids_max.to_string())?;
        if let Some((quota, period)) = limits.cpu_max_us {
            fs::write(leaf.join("cpu.max"), format!("{quota} {period}"))?;
        }
        fs::write(leaf.join("cgroup.procs"), pid.to_string())?;
        Ok(())
    };
    if let Err(err) = write_all() {
        let _ = fs::remove_dir(&leaf);
        return Err(err);
    }
    Ok(leaf)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mock_cgroup_v2_writes_limits_and_kills_tree() {
        let base = std::env::temp_dir().join(format!("fs-cg-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(&base).unwrap();
        fs::write(base.join("cgroup.controllers"), "cpu memory pids\n").unwrap();

        let limits = CgroupLimits {
            memory_max: 256 << 20,
            pids_max: 16,
            cpu_max_us: Some((50_000, 100_000)),
        };
        let leaf = try_create_and_attach(&base, 4242, limits).unwrap();
        assert_eq!(
            fs::read_to_string(leaf.join("memory.max")).unwrap(),
            (256u64 << 20).to_string()
        );
        assert_eq!(fs::read_to_string(leaf.join("pids.max")).unwrap(), "16");
        assert_eq!(
            fs::read_to_string(leaf.join("cpu.max")).unwrap(),
            "50000 100000"
        );
        assert_eq!(
            fs::read_to_string(leaf.join("cgroup.procs")).unwrap(),
            "4242"
        );

        // Verify kill_tree writes "1" into cgroup.kill (use a guard whose drop removes dir).
        let kill_file = leaf.join("cgroup.kill");
        fs::write(&kill_file, "").unwrap();
        let mut guard = CgroupGuard {
            mode: CgroupMode::V2 { path: leaf.clone() },
            killed: false,
        };
        // Simulate killing without removing dir first? Remove happens right after write.
        guard.kill_tree();
        assert!(guard.killed);
        assert_eq!(fs::read_to_string(&kill_file).unwrap(), "1\n");
        let _ = fs::remove_dir_all(&base);
    }
}
