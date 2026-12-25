//! `cgroup v2` resource isolation with swap disablement, `memory.oom.group`,
//! `cgroup.kill`, `populated 0` drain wait, coordinator leaf relocation, and fail-closed strict mode.
use anyhow::{Context, Result, anyhow};
use std::{
    fs,
    path::{Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
    time::{Duration, Instant},
};

static COUNTER: AtomicU64 = AtomicU64::new(0);
const POPULATED_WAIT_TIMEOUT: Duration = Duration::from_millis(500);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CgroupPolicy {
    /// Fail closed when delegated `cgroup v2` cannot be provisioned.
    Strict,
    /// Allow POSIX process-group fallback on unprivileged dev/test hosts only.
    AllowDevFallback,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CgroupLimits {
    pub memory_max: u64,
    pub memory_swap_max: u64,
    pub oom_group: bool,
    pub pids_max: u32,
    pub cpu_max_us: Option<(u64, u64)>,
}

impl Default for CgroupLimits {
    fn default() -> Self {
        Self {
            memory_max: unidock_model::RSS,
            memory_swap_max: 0,
            oom_group: true,
            pids_max: 32,
            cpu_max_us: Some((100_000, 100_000)),
        }
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct CgroupTelemetry {
    pub populated: Option<u64>,
    pub swap_peak: Option<u64>,
    pub oom_kill: u64,
    pub oom_group_kill: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CgroupMode {
    V2 { path: PathBuf, pgid: i32 },
    ProcessGroupFallback { pgid: i32 },
}

/// Owns either a delegated `cgroup v2` leaf directory or a dev-only fallback POSIX process group.
pub struct CgroupGuard {
    mode: CgroupMode,
    killed: bool,
    removed: bool,
    drain_elapsed: Option<Duration>,
}

impl CgroupGuard {
    pub fn policy_from_env() -> CgroupPolicy {
        let strict = std::env::var("FS_CGROUP_STRICT").is_ok_and(|v| v == "1" || v == "true");
        let explicit_root = std::env::var("FS_CGROUP_ROOT").is_ok_and(|v| !v.is_empty());
        if strict || explicit_root {
            CgroupPolicy::Strict
        } else {
            CgroupPolicy::AllowDevFallback
        }
    }

    /// Fail-closed attach: never falls back to `ProcessGroupFallback`.
    pub fn attach_strict(pid: u32, limits: CgroupLimits) -> Result<Self> {
        let root = detect_cgroup_v2_root().context("cgroup v2 root unavailable")?;
        let path = try_create_and_attach(&root, pid, limits)
            .with_context(|| format!("failed to attach pid {pid} to cgroup v2 under {root:?}"))?;
        Ok(Self {
            mode: CgroupMode::V2 {
                path,
                pgid: pid as i32,
            },
            killed: false,
            removed: false,
            drain_elapsed: None,
        })
    }

    /// Attaches `pid` using `policy`. Under `Strict`, any cgroup v2 error fails closed.
    pub fn attach_checked(pid: u32, limits: CgroupLimits, policy: CgroupPolicy) -> Result<Self> {
        match policy {
            CgroupPolicy::Strict => Self::attach_strict(pid, limits),
            CgroupPolicy::AllowDevFallback => {
                if let Some(root) = detect_cgroup_v2_root()
                    && let Ok(path) = try_create_and_attach(&root, pid, limits)
                {
                    return Ok(Self {
                        mode: CgroupMode::V2 {
                            path,
                            pgid: pid as i32,
                        },
                        killed: false,
                        removed: false,
                        drain_elapsed: None,
                    });
                }
                Ok(Self {
                    mode: CgroupMode::ProcessGroupFallback { pgid: pid as i32 },
                    killed: false,
                    removed: false,
                    drain_elapsed: None,
                })
            }
        }
    }

    pub fn attach(pid: u32, limits: CgroupLimits) -> Self {
        Self::attach_checked(pid, limits, CgroupPolicy::AllowDevFallback).expect("dev fallback")
    }

    pub fn mode(&self) -> &CgroupMode {
        &self.mode
    }

    pub fn drain_elapsed(&self) -> Option<Duration> {
        self.drain_elapsed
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
                if wrote {
                    self.drain_elapsed = wait_populated_zero(path, POPULATED_WAIT_TIMEOUT).ok();
                } else if *pgid > 0 {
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

/// Ensures the coordinator process sits in a leaf `<root>/coordinator/cgroup.procs`
/// so sibling worker leaves can enable controllers without violating no-internal-process rules.
pub fn ensure_coordinator_leaf(root: &Path) -> std::io::Result<PathBuf> {
    let leaf = root.join("coordinator");
    if !leaf.exists() {
        fs::create_dir(&leaf)?;
    }
    let pid = std::process::id().to_string();
    fs::write(leaf.join("cgroup.procs"), pid)?;
    let subtree = root.join("cgroup.subtree_control");
    if subtree.is_file() {
        let _ = fs::write(&subtree, "+memory +pids +cpu\n");
    }
    Ok(leaf)
}

pub fn wait_populated_zero(path: &Path, timeout: Duration) -> Result<Duration> {
    let events_file = path.join("cgroup.events");
    if !events_file.is_file() {
        return Ok(Duration::ZERO);
    }
    let start = Instant::now();
    loop {
        if let Ok(content) = fs::read_to_string(&events_file)
            && parse_kv_u64(&content, "populated") == Some(0)
        {
            return Ok(start.elapsed());
        }
        if start.elapsed() >= timeout {
            return Err(anyhow!(
                "cgroup {:?} did not reach populated 0 within {:?}",
                path,
                timeout
            ));
        }
        std::thread::sleep(Duration::from_millis(2));
    }
}

pub fn read_cgroup_telemetry(path: &Path) -> CgroupTelemetry {
    let events = fs::read_to_string(path.join("cgroup.events")).unwrap_or_default();
    let mem_events = fs::read_to_string(path.join("memory.events")).unwrap_or_default();
    let swap_peak = fs::read_to_string(path.join("memory.swap.peak"))
        .ok()
        .and_then(|s| s.trim().parse::<u64>().ok());
    CgroupTelemetry {
        populated: parse_kv_u64(&events, "populated"),
        swap_peak,
        oom_kill: parse_kv_u64(&mem_events, "oom_kill").unwrap_or(0),
        oom_group_kill: parse_kv_u64(&mem_events, "oom_group_kill").unwrap_or(0),
    }
}

fn parse_kv_u64(text: &str, key: &str) -> Option<u64> {
    text.lines().find_map(|ln| {
        let mut it = ln.split_whitespace();
        (it.next() == Some(key))
            .then(|| it.next()?.parse::<u64>().ok())
            .flatten()
    })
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

pub fn try_create_and_attach(
    root: &Path,
    pid: u32,
    limits: CgroupLimits,
) -> std::io::Result<PathBuf> {
    let seq = COUNTER.fetch_add(1, Ordering::Relaxed);
    let leaf = root.join(format!("unidock-{}-{seq}", std::process::id()));
    fs::create_dir(&leaf)?;
    let write_all = || -> std::io::Result<()> {
        fs::write(leaf.join("memory.max"), limits.memory_max.to_string())?;
        fs::write(
            leaf.join("memory.swap.max"),
            limits.memory_swap_max.to_string(),
        )?;
        fs::write(
            leaf.join("memory.oom.group"),
            if limits.oom_group { "1" } else { "0" },
        )?;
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
    fn mock_cgroup_v2_writes_all_limits_waits_populated_zero_and_telemetry() {
        let base = test_tmp_root().join(format!("fs-cg-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(&base).unwrap();
        fs::write(base.join("cgroup.controllers"), "cpu memory pids\n").unwrap();
        fs::write(base.join("cgroup.subtree_control"), "").unwrap();

        let coord = ensure_coordinator_leaf(&base).unwrap();
        assert_eq!(
            fs::read_to_string(coord.join("cgroup.procs")).unwrap(),
            std::process::id().to_string()
        );
        assert_eq!(
            fs::read_to_string(base.join("cgroup.subtree_control")).unwrap(),
            "+memory +pids +cpu\n"
        );

        let limits = CgroupLimits {
            memory_max: 256 << 20,
            memory_swap_max: 0,
            oom_group: true,
            pids_max: 16,
            cpu_max_us: Some((50_000, 100_000)),
        };
        let leaf = try_create_and_attach(&base, 4242, limits).unwrap();
        assert_eq!(
            fs::read_to_string(leaf.join("memory.max")).unwrap(),
            (256u64 << 20).to_string()
        );
        assert_eq!(
            fs::read_to_string(leaf.join("memory.swap.max")).unwrap(),
            "0"
        );
        assert_eq!(
            fs::read_to_string(leaf.join("memory.oom.group")).unwrap(),
            "1"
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

        fs::write(leaf.join("cgroup.kill"), "").unwrap();
        fs::write(leaf.join("cgroup.events"), "populated 0\nfrozen 0\n").unwrap();
        fs::write(leaf.join("memory.events"), "oom_kill 1\noom_group_kill 1\n").unwrap();
        fs::write(leaf.join("memory.swap.peak"), "0\n").unwrap();

        let telemetry = read_cgroup_telemetry(&leaf);
        assert_eq!(telemetry.populated, Some(0));
        assert_eq!(telemetry.swap_peak, Some(0));
        assert_eq!(telemetry.oom_group_kill, 1);

        let mut guard = CgroupGuard {
            mode: CgroupMode::V2 {
                path: leaf.clone(),
                pgid: 0,
            },
            killed: false,
            removed: false,
            drain_elapsed: None,
        };
        guard.kill_tree();
        assert!(guard.killed);
        assert!(guard.drain_elapsed().unwrap() < Duration::from_millis(100));
        assert_eq!(fs::read_to_string(leaf.join("cgroup.kill")).unwrap(), "1\n");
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
            drain_elapsed: None,
        };
        guard.kill_tree();
        let status = child.wait().unwrap();
        assert!(!status.success());
        guard.remove();
        assert!(!leaf.exists());
        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn strict_mode_fails_closed_when_root_missing() {
        unsafe {
            std::env::set_var("FS_CGROUP_ROOT", "/nonexistent-unidock-cgroup-root");
        }
        let res = CgroupGuard::attach_strict(std::process::id(), CgroupLimits::default());
        unsafe {
            std::env::remove_var("FS_CGROUP_ROOT");
        }
        assert!(res.is_err());
    }
}
