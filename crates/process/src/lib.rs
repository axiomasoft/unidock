use anyhow::{Result, ensure};
use std::{
    fs::File,
    io::Seek,
    os::{fd::AsRawFd, unix::process::CommandExt},
    path::Path,
    process::{Child, Command, Stdio},
};
use unidock_model::{RSS, hash_reader};

mod deadline;
pub use deadline::ReaderGuard;
use deadline::{ACTIVE_SECONDS, HARD_SECONDS, Tree};
pub mod cgroup;
pub use cgroup::{CgroupGuard, CgroupLimits, CgroupMode, CgroupPolicy, CgroupTelemetry};

pub const WORKER_STACK_LIMIT: u64 = 8 << 20;

pub fn spawn(path: &Path, expected: &str, work: &Path) -> Result<Child> {
    spawn_timed(path, expected, work, ACTIVE_SECONDS)
}

fn spawn_timed(path: &Path, expected: &str, work: &Path, hard: u32) -> Result<Child> {
    let mut file = File::open(path)?;
    let actual = hash_reader(&mut file)?;
    file.rewind()?;
    ensure!(actual == expected, "Unavailable");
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
        command.pre_exec(move || {
            for (resource, n) in [
                (libc::RLIMIT_AS, RSS),
                (libc::RLIMIT_STACK, WORKER_STACK_LIMIT),
                (libc::RLIMIT_CPU, ACTIVE_SECONDS.into()),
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
            libc::alarm(hard);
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
) -> Result<(
    std::process::ChildStdin,
    std::process::ChildStdout,
    ReaderGuard,
)> {
    let started = std::time::Instant::now();
    let mut child = spawn_timed(path, expected, work, HARD_SECONDS)?;
    let policy = CgroupGuard::policy_from_env();
    match CgroupGuard::attach_checked(child.id(), limits, policy) {
        Ok(guard) => {
            let mut tree = Tree(child, guard);
            let input = tree
                .0
                .stdin
                .take()
                .ok_or_else(|| anyhow::anyhow!("stdin"))?;
            let output = tree
                .0
                .stdout
                .take()
                .ok_or_else(|| anyhow::anyhow!("stdout"))?;
            Ok((input, output, ReaderGuard::start(tree, started)?))
        }
        Err(err) => {
            let _ = child.kill();
            let _ = child.wait();
            Err(err)
        }
    }
}
