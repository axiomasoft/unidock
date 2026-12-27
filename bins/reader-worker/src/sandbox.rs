//! Hardened reader-worker sandbox primitives: sealed memfd scratch, close_range,
//! Landlock LSM (ABI v1..=v7 degradation), and cBPF seccomp kill-process filter.
use anyhow::{Context, Result, ensure};
use seccompiler::{
    BpfProgram, SeccompAction, SeccompCmpArgLen, SeccompCmpOp, SeccompCondition, SeccompFilter,
    SeccompRule, sock_filter,
};
use std::collections::BTreeMap;
use std::fs::File;
use std::os::fd::FromRawFd;

pub const AUDIT_ARCH_X86_64: u32 = 0xc000_003e;
pub const X32_SYSCALL_BIT: u32 = 0x4000_0000;
pub const SECCOMP_RET_KILL_PROCESS: u32 = 0x8000_0000;

const BPF_LD_W_ABS: u16 = 0x20;
const BPF_JMP_JEQ_K: u16 = 0x15;
const BPF_JMP_JGE_K: u16 = 0x35;
const BPF_RET_K: u16 = 0x06;
const SECCOMP_DATA_NR_OFFSET: u32 = 0;
const SECCOMP_DATA_ARCH_OFFSET: u32 = 4;

const LANDLOCK_CREATE_RULESET_VERSION: u32 = 1 << 0;
const LANDLOCK_ACCESS_FS_V1_MASK: u64 = 0x1fff;
const LANDLOCK_ACCESS_FS_REFER: u64 = 1 << 13;
const LANDLOCK_ACCESS_FS_TRUNCATE: u64 = 1 << 14;
const LANDLOCK_ACCESS_FS_IOCTL_DEV: u64 = 1 << 15;
const LANDLOCK_ACCESS_NET_MASK: u64 = 0x3;
const LANDLOCK_SCOPE_MASK: u64 = 0x3;

#[repr(C)]
#[derive(Clone, Copy, Default)]
struct LandlockRulesetAttr {
    handled_access_fs: u64,
    handled_access_net: u64,
    scoped: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LandlockStatus {
    Applied { abi: i64 },
    Unsupported,
}

pub fn allowed_syscalls() -> Vec<i64> {
    use libc::*;
    vec![
        SYS_read,
        SYS_write,
        SYS_writev,
        SYS_close,
        SYS_fstat,
        SYS_brk,
        SYS_mmap,
        SYS_munmap,
        SYS_mremap,
        SYS_mprotect,
        SYS_madvise,
        SYS_futex,
        SYS_clock_gettime,
        SYS_getrandom,
        SYS_rt_sigreturn,
        SYS_rt_sigprocmask,
        SYS_sigaltstack,
        SYS_exit,
        SYS_exit_group,
        SYS_sched_yield,
    ]
}

/// Fallback FD closer used when `SYS_close_range` returns `ENOSYS`.
/// Scans `/proc/self/fd` first (closing collected FDs after closing the dirfd), falling back
/// to `RLIMIT_NOFILE` bounded iteration if `/proc` is unavailable.
pub fn close_stray_fds_fallback(min_fd: u32) -> Result<()> {
    let min_i32 = i32::try_from(min_fd).unwrap_or(i32::MAX);
    if let Ok(entries) = std::fs::read_dir("/proc/self/fd") {
        let mut fds = Vec::new();
        for entry in entries.flatten() {
            if let Ok(name) = entry.file_name().into_string()
                && let Ok(fd) = name.parse::<i32>()
                && fd >= min_i32
            {
                fds.push(fd);
            }
        }
        // `entries` is dropped here before closing collected FDs so its own dirfd is already closed.
        for fd in fds {
            unsafe { libc::close(fd) };
        }
        return Ok(());
    }
    let mut lim = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    let max_fd = if unsafe { libc::getrlimit(libc::RLIMIT_NOFILE, &mut lim) } == 0 {
        lim.rlim_cur.min(65_536) as i32
    } else {
        4_096
    };
    for fd in min_i32..max_fd {
        unsafe { libc::close(fd) };
    }
    Ok(())
}

/// Closes every file descriptor >= `min_fd` immediately (with `/proc/self/fd` / rlimit fallback on ENOSYS).
pub fn close_stray_fds(min_fd: u32) -> Result<()> {
    let rc = unsafe { libc::syscall(libc::SYS_close_range, min_fd, u32::MAX, 0u32) };
    if rc == 0 {
        return Ok(());
    }
    let err = std::io::Error::last_os_error();
    if err.raw_os_error() == Some(libc::ENOSYS) {
        return close_stray_fds_fallback(min_fd);
    }
    Err(err.into())
}

/// Checks available space on the worker scratch directory (`.`), `/dev/shm`, and physical memory
/// bounds (`sysinfo`) before reserving a sealed `memfd` scratch mapping.
pub fn check_scratch_space(size: u64) -> Result<()> {
    for (idx, path) in [c".", c"/dev/shm"].into_iter().enumerate() {
        let mut st: libc::statvfs = unsafe { std::mem::zeroed() };
        if unsafe { libc::statvfs(path.as_ptr(), &mut st) } == 0 {
            let avail = (st.f_bavail as u128).saturating_mul(st.f_frsize as u128);
            if avail < size as u128 {
                return Err(std::io::Error::from_raw_os_error(libc::ENOSPC).into());
            }
        } else if idx == 0 {
            return Err(std::io::Error::last_os_error().into());
        }
    }
    let mut info: libc::sysinfo = unsafe { std::mem::zeroed() };
    if unsafe { libc::sysinfo(&mut info) } == 0 {
        let unit = (info.mem_unit as u128).max(1);
        let total_ram = (info.totalram as u128).saturating_mul(unit);
        if (size as u128) > total_ram {
            return Err(std::io::Error::from_raw_os_error(libc::ENOSPC).into());
        }
    }
    Ok(())
}

/// Creates a sealed anonymous `memfd` backed by direct `fallocate(2)` (never `posix_fallocate`).
pub fn create_sealed_memfd(size: u64) -> Result<File> {
    let size_off = libc::off_t::try_from(size).context("scratch size overflow")?;
    let fd = unsafe {
        libc::memfd_create(
            c"unidock-scratch".as_ptr(),
            libc::MFD_CLOEXEC | libc::MFD_ALLOW_SEALING,
        )
    };
    if fd < 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    let file = unsafe { File::from_raw_fd(fd) };
    let falloc_rc = unsafe { libc::fallocate(fd, 0, 0, size_off) };
    if falloc_rc != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    let seals = libc::F_SEAL_SHRINK | libc::F_SEAL_GROW | libc::F_SEAL_SEAL;
    let seal_rc = unsafe { libc::fcntl(fd, libc::F_ADD_SEALS, seals) };
    if seal_rc != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok(file)
}

/// Allocates a private sealed `memfd` mapping. Returns `Err(io::Error)` with `ENOSPC`/`EDQUOT`
/// when the scratch filesystem cannot satisfy `size`.
pub fn allocate_sealed_scratch(size: u64) -> Result<memmap2::MmapMut> {
    check_scratch_space(size)?;
    let file = create_sealed_memfd(size)?;
    let mapped = unsafe { memmap2::MmapMut::map_mut(&file)? };
    drop(file);
    Ok(mapped)
}

pub fn landlock_abi_version() -> Option<i64> {
    #[cfg(target_os = "linux")]
    {
        let ver = unsafe {
            libc::syscall(
                libc::SYS_landlock_create_ruleset,
                std::ptr::null::<LandlockRulesetAttr>(),
                0usize,
                LANDLOCK_CREATE_RULESET_VERSION,
            )
        };
        if ver >= 1 { Some(ver as i64) } else { None }
    }
    #[cfg(not(target_os = "linux"))]
    {
        None
    }
}

/// Applies a deny-all Landlock LSM ruleset degrading cleanly across ABI v7..=v1.
pub fn apply_landlock() -> Result<LandlockStatus> {
    let Some(abi) = landlock_abi_version() else {
        return Ok(LandlockStatus::Unsupported);
    };
    let mut handled_fs = LANDLOCK_ACCESS_FS_V1_MASK;
    if abi >= 2 {
        handled_fs |= LANDLOCK_ACCESS_FS_REFER;
    }
    if abi >= 3 {
        handled_fs |= LANDLOCK_ACCESS_FS_TRUNCATE;
    }
    if abi >= 5 {
        handled_fs |= LANDLOCK_ACCESS_FS_IOCTL_DEV;
    }
    let attr = LandlockRulesetAttr {
        handled_access_fs: handled_fs,
        handled_access_net: if abi >= 4 {
            LANDLOCK_ACCESS_NET_MASK
        } else {
            0
        },
        scoped: if abi >= 6 { LANDLOCK_SCOPE_MASK } else { 0 },
    };
    let attr_size = if abi >= 6 {
        24usize
    } else if abi >= 4 {
        16usize
    } else {
        8usize
    };
    let ruleset_fd = unsafe {
        libc::syscall(
            libc::SYS_landlock_create_ruleset,
            &attr as *const LandlockRulesetAttr,
            attr_size,
            0u32,
        )
    };
    if ruleset_fd < 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    let fd = unsafe { File::from_raw_fd(ruleset_fd as i32) };
    let no_new_privs = unsafe { libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) };
    if no_new_privs != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    let restrict_rc = unsafe { libc::syscall(libc::SYS_landlock_restrict_self, ruleset_fd, 0u32) };
    drop(fd);
    if restrict_rc != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok(LandlockStatus::Applied { abi })
}

/// Builds a cBPF seccomp program with an explicit `AUDIT_ARCH_X86_64` and `__X32_SYSCALL_BIT`
/// prologue, W^X (`!PROT_EXEC`) enforcement on `mmap`/`mprotect`, and default
/// `SECCOMP_RET_KILL_PROCESS` action.
pub fn build_seccomp_program() -> Result<BpfProgram> {
    let mut rules: BTreeMap<i64, Vec<SeccompRule>> = BTreeMap::new();
    for nr in allowed_syscalls() {
        if nr == libc::SYS_mmap || nr == libc::SYS_mprotect {
            let no_exec = SeccompRule::new(vec![SeccompCondition::new(
                2,
                SeccompCmpArgLen::Qword,
                SeccompCmpOp::MaskedEq(libc::PROT_EXEC as u64),
                0,
            )?])?;
            rules.insert(nr, vec![no_exec]);
        } else {
            rules.insert(nr, vec![]);
        }
    }
    let base: BpfProgram = SeccompFilter::new(
        rules,
        SeccompAction::KillProcess,
        SeccompAction::Allow,
        std::env::consts::ARCH.try_into()?,
    )?
    .try_into()?;

    #[cfg(target_arch = "x86_64")]
    let mut program = vec![
        // 0: load seccomp_data.arch
        sock_filter {
            code: BPF_LD_W_ABS,
            jt: 0,
            jf: 0,
            k: SECCOMP_DATA_ARCH_OFFSET,
        },
        // 1: if arch == AUDIT_ARCH_X86_64 skip KILL
        sock_filter {
            code: BPF_JMP_JEQ_K,
            jt: 1,
            jf: 0,
            k: AUDIT_ARCH_X86_64,
        },
        // 2: kill process on mismatched arch
        sock_filter {
            code: BPF_RET_K,
            jt: 0,
            jf: 0,
            k: SECCOMP_RET_KILL_PROCESS,
        },
        // 3: load seccomp_data.nr
        sock_filter {
            code: BPF_LD_W_ABS,
            jt: 0,
            jf: 0,
            k: SECCOMP_DATA_NR_OFFSET,
        },
        // 4: if nr >= __X32_SYSCALL_BIT kill process
        sock_filter {
            code: BPF_JMP_JGE_K,
            jt: 0,
            jf: 1,
            k: X32_SYSCALL_BIT,
        },
        // 5: kill process on x32 ABI syscall
        sock_filter {
            code: BPF_RET_K,
            jt: 0,
            jf: 0,
            k: SECCOMP_RET_KILL_PROCESS,
        },
    ];
    #[cfg(not(target_arch = "x86_64"))]
    let mut program = Vec::new();
    program.extend(base);
    Ok(program)
}

pub fn apply_seccomp() -> Result<()> {
    let rc = unsafe { libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) };
    if rc != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    let code = build_seccomp_program()?;
    seccompiler::apply_filter(&code)?;
    Ok(())
}

/// Applies the full worker isolation sequence: close stray FDs, Landlock deny-all,
/// verify filesystem denial before seccomp, then install kill-process cBPF seccomp.
pub fn isolate() -> Result<LandlockStatus> {
    // Pin POSIX UTC0 and warm glibc tzset() before seccomp so libarchive never calls openat("/etc/localtime").
    unsafe {
        libc::setenv(c"TZ".as_ptr(), c"UTC0".as_ptr(), 1);
        libc::tzset();
    }
    close_stray_fds(3)?;
    let landlock = apply_landlock()?;
    if matches!(landlock, LandlockStatus::Applied { .. }) {
        ensure!(
            std::fs::File::open("/").is_err(),
            "landlock failed to deny root open"
        );
    }
    apply_seccomp()?;
    Ok(landlock)
}
