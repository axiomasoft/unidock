use anyhow::{Result, ensure};
use fasynthes_model::{RSS, hash};
use std::{
    fs::File,
    io::Read,
    os::{fd::AsRawFd, unix::process::CommandExt},
    path::Path,
    process::{Child, Command, Stdio},
};

pub mod cgroup;
pub use cgroup::{CgroupGuard, CgroupLimits, CgroupMode};

pub fn spawn(path: &Path, expected: &str, work: &Path) -> Result<Child> {
    let file = File::open(path)?;
    let mut image = Vec::new();
    (&file).take(64 << 20).read_to_end(&mut image)?;
    ensure!(hash(image) == expected, "Unavailable");
    // Execute the same open inode. The child rechecks its own image before hello.
    let mut command = Command::new(format!("/proc/self/fd/{}", file.as_raw_fd()));
    command
        .env_clear()
        .current_dir(work)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    unsafe {
        command.pre_exec(|| {
            // Isolate into its own process group so fallback killpg tears down the full tree.
            let _ = libc::setpgid(0, 0);
            for (resource, n) in [
                (libc::RLIMIT_AS, RSS),
                (libc::RLIMIT_CPU, 30),
                (libc::RLIMIT_CORE, 0),
                (libc::RLIMIT_FSIZE, fasynthes_model::EXPANDED),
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

/// Spawns an isolated worker and attaches a `cgroup v2` guard (with process-group fallback).
pub fn spawn_guarded(
    path: &Path,
    expected: &str,
    work: &Path,
    limits: CgroupLimits,
) -> Result<(Child, CgroupGuard)> {
    let child = spawn(path, expected, work)?;
    let guard = CgroupGuard::attach(child.id(), limits);
    Ok((child, guard))
}
