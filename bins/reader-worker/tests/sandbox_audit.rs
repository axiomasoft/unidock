//! 9 negative reader-worker sandbox audit tests verifying seccomp SIGSYS kill-process,
//! __X32_SYSCALL_BIT blocking, Landlock LSM denial, close_range EBADF,
//! memfd seals EPERM, and scratch ENOSPC.
//! (The 10th cgroup v2 test lives in `crates/process/tests/sandbox_audit.rs` to keep
//! `unidock-reader-worker` completely decoupled from `unidock-process`.)
use std::fs;
use std::os::fd::AsRawFd;
use unidock_reader_worker::sandbox::{
    LandlockStatus, X32_SYSCALL_BIT, apply_landlock, apply_seccomp, check_scratch_space,
    close_stray_fds, create_sealed_memfd,
};

fn fork_and_wait(child_fn: impl FnOnce() -> i32) -> (Option<i32>, Option<i32>) {
    let pid = unsafe { libc::fork() };
    assert!(pid >= 0, "fork failed");
    if pid == 0 {
        let code = child_fn();
        unsafe { libc::_exit(code) };
    }
    let mut status: libc::c_int = 0;
    let rc = unsafe { libc::waitpid(pid, &mut status, 0) };
    assert_eq!(rc, pid, "waitpid failed");
    if libc::WIFSIGNALED(status) {
        (None, Some(libc::WTERMSIG(status)))
    } else if libc::WIFEXITED(status) {
        (Some(libc::WEXITSTATUS(status)), None)
    } else {
        (None, None)
    }
}

fn assert_killed_by_sigsys(f: impl FnOnce()) {
    let (_exit, sig) = fork_and_wait(|| {
        if apply_seccomp().is_err() {
            return 99;
        }
        f();
        0
    });
    assert_eq!(sig, Some(libc::SIGSYS), "expected SIGSYS, got sig={sig:?}");
}

#[test]
fn seccomp_kills_openat_sigsys() {
    assert_killed_by_sigsys(|| unsafe {
        libc::syscall(
            libc::SYS_openat,
            libc::AT_FDCWD,
            c"/etc/passwd".as_ptr(),
            libc::O_RDONLY,
            0,
        );
    });
}

#[test]
fn seccomp_kills_socket_sigsys() {
    assert_killed_by_sigsys(|| unsafe {
        libc::syscall(libc::SYS_socket, libc::AF_INET, libc::SOCK_STREAM, 0);
    });
}

#[test]
fn seccomp_kills_x32_syscall_bit_sigsys() {
    assert_killed_by_sigsys(|| unsafe {
        libc::syscall((X32_SYSCALL_BIT | (libc::SYS_getpid as u32)) as libc::c_long);
    });
}

#[test]
fn seccomp_kills_io_uring_clone3_ptrace_userfaultfd_sigsys() {
    for nr in [
        libc::SYS_io_uring_setup,
        libc::SYS_clone3,
        libc::SYS_ptrace,
        libc::SYS_userfaultfd,
    ] {
        assert_killed_by_sigsys(|| unsafe {
            libc::syscall(nr, 0, 0, 0, 0);
        });
    }
}

#[test]
fn seccomp_kills_execve_pidfd_open_by_handle_sigsys() {
    for nr in [
        libc::SYS_execve,
        libc::SYS_execveat,
        libc::SYS_pidfd_open,
        libc::SYS_open_by_handle_at,
    ] {
        assert_killed_by_sigsys(|| unsafe {
            libc::syscall(nr, 0, 0, 0, 0);
        });
    }
}

#[test]
fn landlock_denies_fs_and_tcp_eacces() {
    let (code, sig) = fork_and_wait(|| {
        let status = match apply_landlock() {
            Ok(s) => s,
            Err(_) => return 10,
        };
        if !matches!(status, LandlockStatus::Applied { .. }) {
            // Host kernel lacks Landlock; skip enforcement assertion gracefully.
            return 0;
        }
        let open_err = fs::File::open("/").unwrap_err().raw_os_error();
        if !matches!(open_err, Some(libc::EACCES | libc::EPERM)) {
            return 11;
        }
        if let LandlockStatus::Applied { abi } = status
            && abi >= 4
        {
            let fd = unsafe { libc::socket(libc::AF_INET, libc::SOCK_STREAM, 0) };
            if fd >= 0 {
                let addr = libc::sockaddr_in {
                    sin_family: libc::AF_INET as u16,
                    sin_port: 80u16.to_be(),
                    sin_addr: libc::in_addr {
                        s_addr: u32::from_ne_bytes([127, 0, 0, 1]),
                    },
                    sin_zero: [0; 8],
                };
                let rc = unsafe {
                    libc::connect(
                        fd,
                        &addr as *const libc::sockaddr_in as *const libc::sockaddr,
                        std::mem::size_of::<libc::sockaddr_in>() as u32,
                    )
                };
                let err = std::io::Error::last_os_error().raw_os_error();
                unsafe { libc::close(fd) };
                if rc == 0 || !matches!(err, Some(libc::EACCES | libc::EPERM)) {
                    return 12;
                }
            }
        }
        0
    });
    assert_eq!(sig, None);
    assert_eq!(code, Some(0));
}

#[test]
fn close_range_closes_leaked_fd_ebadf() {
    let (code, sig) = fork_and_wait(|| {
        let leaked = unsafe { libc::open(c"/dev/null".as_ptr(), libc::O_RDONLY) };
        if leaked < 3 {
            return 20;
        }
        if close_stray_fds(3).is_err() {
            return 21;
        }
        let rc = unsafe { libc::fcntl(leaked, libc::F_GETFD) };
        let err = std::io::Error::last_os_error().raw_os_error();
        if rc == -1 && err == Some(libc::EBADF) {
            0
        } else {
            22
        }
    });
    assert_eq!(sig, None);
    assert_eq!(code, Some(0));
}

#[test]
fn memfd_seals_block_truncate_eperm() {
    let f = create_sealed_memfd(4096).expect("create sealed memfd");
    let fd = f.as_raw_fd();
    let seals = unsafe { libc::fcntl(fd, libc::F_GET_SEALS) };
    let expected = libc::F_SEAL_SHRINK | libc::F_SEAL_GROW | libc::F_SEAL_SEAL;
    assert_eq!(seals & expected, expected);
    assert_eq!(unsafe { libc::ftruncate(fd, 8192) }, -1);
    assert_eq!(
        std::io::Error::last_os_error().raw_os_error(),
        Some(libc::EPERM)
    );
    assert_eq!(unsafe { libc::ftruncate(fd, 1024) }, -1);
    assert_eq!(
        std::io::Error::last_os_error().raw_os_error(),
        Some(libc::EPERM)
    );
}

#[test]
fn scratch_enospc_rejects_oversized_reservation() {
    let err = check_scratch_space(u64::MAX / 2).unwrap_err();
    let io_err = err.downcast_ref::<std::io::Error>().unwrap();
    assert_eq!(io_err.raw_os_error(), Some(libc::ENOSPC));
}

#[test]
fn seccomp_kills_prot_exec_mmap_and_mprotect_sigsys() {
    assert_killed_by_sigsys(|| unsafe {
        libc::mmap(
            std::ptr::null_mut(),
            4096,
            libc::PROT_READ | libc::PROT_EXEC,
            libc::MAP_PRIVATE | libc::MAP_ANONYMOUS,
            -1,
            0,
        );
    });
    assert_killed_by_sigsys(|| unsafe {
        let p = libc::mmap(
            std::ptr::null_mut(),
            4096,
            libc::PROT_READ | libc::PROT_WRITE,
            libc::MAP_PRIVATE | libc::MAP_ANONYMOUS,
            -1,
            0,
        );
        if p != libc::MAP_FAILED {
            libc::mprotect(p, 4096, libc::PROT_READ | libc::PROT_EXEC);
        }
    });
}

#[test]
fn close_stray_fds_fallback_closes_leaked_fd() {
    let (code, sig) = fork_and_wait(|| {
        let leaked = unsafe { libc::open(c"/dev/null".as_ptr(), libc::O_RDONLY) };
        if leaked < 3 {
            return 20;
        }
        if unidock_reader_worker::sandbox::close_stray_fds_fallback(3).is_err() {
            return 21;
        }
        let rc = unsafe { libc::fcntl(leaked, libc::F_GETFD) };
        let err = std::io::Error::last_os_error().raw_os_error();
        if rc == -1 && err == Some(libc::EBADF) {
            0
        } else {
            22
        }
    });
    assert_eq!(sig, None);
    assert_eq!(code, Some(0));
}
