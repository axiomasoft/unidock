use anyhow::{Result, ensure};
use std::{
    fs::File,
    io::Read,
    os::{fd::AsRawFd, unix::process::CommandExt},
    path::Path,
    process::{Child, Command, Stdio},
};
use unidock_model::{RSS, hash};

pub mod cgroup;
pub use cgroup::{CgroupGuard, CgroupLimits, CgroupMode, CgroupPolicy, CgroupTelemetry};

pub const WORKER_STACK_LIMIT: u64 = 8 << 20;

pub fn spawn(path: &Path, expected: &str, work: &Path) -> Result<Child> {
    let file = File::open(path)?;
    let mut image = Vec::new();
    (&file).take(64 << 20).read_to_end(&mut image)?;
    ensure!(hash(image) == expected, "Unavailable");
    // Execute the same open inode. The child rechecks its own image before hello.
    let mut command = Command::new(format!("/proc/self/fd/{}", file.as_raw_fd()));
    command
        .env_clear()
        .env("TZ", "UTC0")
        .current_dir(work)
        .process_group(0)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    unsafe {
        command.pre_exec(|| {
            for (resource, n) in [
                (libc::RLIMIT_AS, RSS),
                (libc::RLIMIT_STACK, WORKER_STACK_LIMIT),
                (libc::RLIMIT_CPU, 30),
                (libc::RLIMIT_CORE, 0),
                (libc::RLIMIT_FSIZE, unidock_model::EXPANDED),
            ] {
                if libc::setrlimit(
                    resource,
                    &libc::rlimit {
                        rlim_cur: n,
                        rlim_max: n,
                    },
                ) != 0
                {
                    return Err(std::io::Error::last_os_error());
                }
            }
            if libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0
                || libc::syscall(
                    libc::SYS_close_range,
                    3u32,
                    u32::MAX,
                    libc::CLOSE_RANGE_CLOEXEC,
                ) != 0
            {
                return Err(std::io::Error::last_os_error());
            }
            libc::alarm(30);
            Ok(())
        });
    }
    Ok(command.spawn()?)
}

/// Spawns an isolated worker and attaches a `cgroup v2` guard.
/// Fails closed when `FS_CGROUP_STRICT=1` or `FS_CGROUP_ROOT` is configured.
pub fn spawn_guarded(
    path: &Path,
    expected: &str,
    work: &Path,
    limits: CgroupLimits,
) -> Result<(Child, CgroupGuard)> {
    let mut child = spawn(path, expected, work)?;
    let policy = CgroupGuard::policy_from_env();
    match CgroupGuard::attach_checked(child.id(), limits, policy) {
        Ok(guard) => Ok((child, guard)),
        Err(err) => {
            let _ = child.kill();
            let _ = child.wait();
            Err(err)
        }
    }
}
