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
            memory_max: unidock_model::RSS,
            pids_max: 32,
            cpu_max_us: Some((100_000, 100_000)),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CgroupMode {
    V2 { path: PathBuf, pgid: i32 },
    ProcessGroupFallback { pgid: i32 },
}

/// Owns either a delegated `cgroup v2` leaf directory or a fallback POSIX process group.
pub struct CgroupGuard {
    mode: CgroupMode,
    killed: bool,
    removed: bool,
}

impl CgroupGuard {
    /// Attempts to attach `pid` to a new leaf under `FS_CGROUP_ROOT` (if writable with
    /// `cgroup.controllers`), otherwise falls back to killing its process group.
    pub fn attach(pid: u32, limits: CgroupLimits) -> Self {
        if let Some(root) = detect_cgroup_v2_root()
            && let Ok(path) = try_create_and_attach(&root, pid, limits)
        {
            return Self {
                mode: CgroupMode::V2 {
                    path,
                    pgid: pid as i32,
                },
                killed: false,
                removed: false,
            };
        }
        Self {
            mode: CgroupMode::ProcessGroupFallback { pgid: pid as i32 },
            killed: false,
            removed: false,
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
            CgroupMode::V2 { path, pgid } => {
                let wrote = fs::OpenOptions::new()
                    .write(true)
                    .open(path.join("cgroup.kill"))
                    .and_then(|mut f| std::io::Write::write_all(&mut f, b"1\n"))
                    .is_ok();
                if !wrote && *pgid > 0 {
                    unsafe {
                        libc::killpg(*pgid, libc::SIGKILL);
                    }
                }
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

    /// Removes the leaf cgroup directory. Call only after the child has been reaped.
    pub fn remove(&mut self) {
        if self.removed {
            return;
        }
        self.removed = true;
        if let CgroupMode::V2 { path, .. } = &self.mode {
            for _ in 0..50 {
                match fs::remove_dir(path) {
                    Err(e) if e.raw_os_error() == Some(libc::EBUSY) => {
                        std::thread::sleep(std::time::Duration::from_millis(10));
                    }
                    _ => break,
                }
            }
        }
    }
}

impl Drop for CgroupGuard {
    fn drop(&mut self) {
        self.kill_tree();
        self.remove();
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
    let leaf = root.join(format!("unidock-{}-{seq}", std::process::id()));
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

    fn test_tmp_root() -> PathBuf {
        std::env::var("TMPDIR")
            .map(PathBuf::from)
            .unwrap_or_else(|_| PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../tmp"))
    }

    #[test]
    fn mock_cgroup_v2_writes_limits_and_kills_tree() {
        let base = test_tmp_root().join(format!("fs-cg-test-{}", std::process::id()));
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

        let kill_file = leaf.join("cgroup.kill");
        fs::write(&kill_file, "").unwrap();
        let mut guard = CgroupGuard {
            mode: CgroupMode::V2 {
                path: leaf.clone(),
                pgid: 0,
            },
            killed: false,
            removed: false,
        };
        guard.kill_tree();
        assert!(guard.killed);
        assert_eq!(fs::read_to_string(&kill_file).unwrap(), "1\n");
        assert!(leaf.exists());
        guard.remove();
        assert!(guard.removed);
        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn cgroup_v2_without_kill_file_falls_back_to_killpg_and_removes() {
        let base = test_tmp_root().join(format!("fs-cg-fallback-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        let leaf = base.join("leaf");
        fs::create_dir_all(&leaf).unwrap();

        let mut child = std::process::Command::new("sleep");
        child
            .arg("30")
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null());
        std::os::unix::process::CommandExt::process_group(&mut child, 0);
        let mut child = child.spawn().unwrap();
        let pgid = child.id() as i32;

        let mut guard = CgroupGuard {
            mode: CgroupMode::V2 {
                path: leaf.clone(),
                pgid,
            },
            killed: false,
            removed: false,
        };
        // No cgroup.kill exists -> fs::write fails on ENOENT, fallback killpg kills the child.
        guard.kill_tree();
        let status = child.wait().unwrap();
        assert!(!status.success());
        guard.remove();
        assert!(!leaf.exists());
        let _ = fs::remove_dir_all(&base);
    }
}
