//! Hardened sandbox for `pdf-render-worker`: close_range, deny-all Landlock, and cBPF seccomp.
use anyhow::{Result, ensure};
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

/// Strictly minimal syscall allowlist: zero filesystem open/stat/read-path, zero network, zero exec.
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
        SYS_sched_getaffinity,
    ]
}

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
        sock_filter {
            code: BPF_LD_W_ABS,
            jt: 0,
            jf: 0,
            k: SECCOMP_DATA_ARCH_OFFSET,
        },
        sock_filter {
            code: BPF_JMP_JEQ_K,
            jt: 1,
            jf: 0,
            k: AUDIT_ARCH_X86_64,
        },
        sock_filter {
            code: BPF_RET_K,
            jt: 0,
            jf: 0,
            k: SECCOMP_RET_KILL_PROCESS,
        },
        sock_filter {
            code: BPF_LD_W_ABS,
            jt: 0,
            jf: 0,
            k: SECCOMP_DATA_NR_OFFSET,
        },
        sock_filter {
            code: BPF_JMP_JGE_K,
            jt: 0,
            jf: 1,
            k: X32_SYSCALL_BIT,
        },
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

pub fn isolate() -> Result<LandlockStatus> {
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
