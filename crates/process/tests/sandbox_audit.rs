//! Negative sandbox audit test #10: cgroup v2 swap disablement, oom.group,
//! coordinator leaf relocation, populated 0 drain, telemetry, and strict fail-closed mode.
use std::fs;
use std::path::PathBuf;
use std::time::Duration;
use unidock_process::{
    CgroupGuard, CgroupLimits,
    cgroup::{
        ensure_coordinator_leaf, read_cgroup_telemetry, try_create_and_attach, wait_populated_zero,
    },
};

#[test]
fn cgroup_v2_limits_populated_zero_and_fail_closed() {
    let base = std::env::var("TMPDIR")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../tmp"))
        .join(format!("fs-cg-audit-{}", std::process::id()));
    let _ = fs::remove_dir_all(&base);
    fs::create_dir_all(&base).unwrap();
    fs::write(base.join("cgroup.controllers"), "cpu memory pids\n").unwrap();
    fs::write(base.join("cgroup.subtree_control"), "").unwrap();

    ensure_coordinator_leaf(&base).unwrap();
    let leaf = try_create_and_attach(&base, std::process::id(), CgroupLimits::default()).unwrap();
    assert_eq!(
        fs::read_to_string(leaf.join("memory.swap.max")).unwrap(),
        "0"
    );
    assert_eq!(
        fs::read_to_string(leaf.join("memory.oom.group")).unwrap(),
        "1"
    );

    fs::write(leaf.join("cgroup.events"), "populated 0\n").unwrap();
    fs::write(leaf.join("memory.events"), "oom_kill 1\noom_group_kill 1\n").unwrap();
    fs::write(leaf.join("memory.swap.peak"), "0\n").unwrap();

    let elapsed = wait_populated_zero(&leaf, Duration::from_millis(100)).unwrap();
    assert!(elapsed < Duration::from_millis(100));
    let tel = read_cgroup_telemetry(&leaf);
    assert!(tel.oom_group_kill >= 1);
    assert_eq!(tel.swap_peak, Some(0));
    let _ = fs::remove_dir_all(&base);

    unsafe {
        std::env::set_var("FS_CGROUP_ROOT", "/definitely-missing-cgroup-dir");
    }
    let strict_err = CgroupGuard::attach_strict(std::process::id(), CgroupLimits::default());
    unsafe {
        std::env::remove_var("FS_CGROUP_ROOT");
    }
    assert!(strict_err.is_err());
}

#[test]
fn cgroup_v2_pdf_render_worker_preset_enforces_256mib_and_no_swap() {
    let base = std::env::var("TMPDIR")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../tmp"))
        .join(format!("fs-cg-render-{}", std::process::id()));
    let _ = fs::remove_dir_all(&base);
    fs::create_dir_all(&base).unwrap();
    let limits = CgroupLimits {
        memory_max: 256 << 20,
        memory_swap_max: 0,
        oom_group: true,
        pids_max: 16,
        cpu_max_us: Some((100_000, 100_000)),
    };
    let leaf = try_create_and_attach(&base, std::process::id(), limits).unwrap();
    assert_eq!(
        fs::read_to_string(leaf.join("memory.max")).unwrap(),
        (256u64 << 20).to_string()
    );
    assert_eq!(
        fs::read_to_string(leaf.join("memory.swap.max")).unwrap(),
        "0"
    );
    assert_eq!(fs::read_to_string(leaf.join("pids.max")).unwrap(), "16");
    let _ = fs::remove_dir_all(&base);
}
