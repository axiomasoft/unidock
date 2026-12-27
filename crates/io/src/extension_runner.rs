//! Unix-socket Wire v1 framing, Landlock ABI probing, and isolated domain-worker
//! roundtrip runner verified through `BiscuitAuthorizer` and `ProofAndCoverageGate`.

use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};
use std::io::{Read, Write};
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::time::Duration;
use unidock_core::extensions::{
    BiscuitAuthorizer, BiscuitToken, DomainModuleV2Output, PgSessionScope, ProofAndCoverageGate,
    WorkerIsolationProfile,
};
use unidock_model::Error;

pub const MAX_WIRE_V1_FRAME_BYTES: usize = 16 * 1024 * 1024;
pub const SOCKET_IO_TIMEOUT: Duration = Duration::from_secs(30);
const LANDLOCK_CREATE_RULESET_VERSION: u32 = 1;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WireV1Request {
    pub protocol: String,
    pub task_id: String,
    pub tenant_id: String,
    pub gate_epoch: i64,
    pub allowed_revs: Vec<String>,
    pub payload: serde_json::Value,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WireV1Response {
    pub protocol: String,
    pub output: DomainModuleV2Output,
}

/// Writes a length-prefixed JSON Wire v1 frame (`u32 BE` length + UTF-8 JSON body).
pub fn send_wire_v1<W: Write, T: Serialize>(writer: &mut W, message: &T) -> Result<()> {
    let raw = serde_json::to_vec(message)?;
    ensure!(raw.len() <= MAX_WIRE_V1_FRAME_BYTES, Error::Limit);
    let len = u32::try_from(raw.len()).map_err(|_| anyhow::anyhow!(Error::Limit))?;
    writer.write_all(&len.to_be_bytes())?;
    writer.write_all(&raw)?;
    writer.flush()?;
    Ok(())
}

/// Reads a length-prefixed JSON Wire v1 frame with strict maximum size enforcement.
pub fn recv_wire_v1<R: Read, T: for<'de> Deserialize<'de>>(reader: &mut R) -> Result<T> {
    let mut len_buf = [0u8; 4];
    reader.read_exact(&mut len_buf)?;
    let len = u32::from_be_bytes(len_buf) as usize;
    ensure!(len > 0 && len <= MAX_WIRE_V1_FRAME_BYTES, Error::Limit);
    let mut buf = vec![0u8; len];
    reader.read_exact(&mut buf)?;
    Ok(serde_json::from_slice(&buf)?)
}

/// Queries the running Linux kernel for the supported Landlock ABI version (0 if unavailable).
#[cfg(target_os = "linux")]
pub fn probe_landlock_abi() -> u32 {
    let rc = unsafe {
        libc::syscall(
            libc::SYS_landlock_create_ruleset,
            std::ptr::null::<libc::c_void>(),
            0usize,
            LANDLOCK_CREATE_RULESET_VERSION,
        )
    };
    if rc > 0 { rc as u32 } else { 0 }
}

#[cfg(not(target_os = "linux"))]
pub fn probe_landlock_abi() -> u32 {
    0
}

#[cfg(target_os = "linux")]
fn verify_peer_cred(stream: &UnixStream, expected_uid: u32, expected_gid: u32) -> Result<()> {
    use std::os::fd::AsRawFd;
    let mut cred = libc::ucred {
        pid: 0,
        uid: u32::MAX,
        gid: u32::MAX,
    };
    let mut len = std::mem::size_of::<libc::ucred>() as libc::socklen_t;
    let rc = unsafe {
        libc::getsockopt(
            stream.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_PEERCRED,
            &mut cred as *mut libc::ucred as *mut libc::c_void,
            &mut len,
        )
    };
    ensure!(
        rc == 0 && len as usize == std::mem::size_of::<libc::ucred>(),
        Error::Denied
    );
    ensure!(
        cred.uid == expected_uid && cred.gid == expected_gid,
        Error::Denied
    );
    Ok(())
}

#[cfg(not(target_os = "linux"))]
fn verify_peer_cred(_stream: &UnixStream, _expected_uid: u32, _expected_gid: u32) -> Result<()> {
    Ok(())
}

#[allow(clippy::too_many_arguments)]
/// Executes a single isolated domain-worker call over a Unix socket under Wire v1:
/// 1. Validates the worker isolation profile (Barrier 3) and exact socket path binding.
/// 2. Authorizes the Ed25519 Biscuit token (Barrier 1) to derive `PgSessionScope`.
/// 3. Connects with strict I/O timeouts, verifies peer `SO_PEERCRED`, and sends explicit `allowed_revs`.
/// 4. Validates the returned `DomainModuleV2Output` through `ProofAndCoverageGate` (Barrier 4).
pub fn run_isolated_domain_worker_over_unix_socket(
    profile: &WorkerIsolationProfile,
    socket_path: &Path,
    token: &BiscuitToken,
    root_public_key: &[u8],
    expected_tenant: &str,
    expected_task: &str,
    current_gate_epoch: i64,
    now_unix_secs: u64,
    payload: serde_json::Value,
) -> Result<(PgSessionScope, DomainModuleV2Output)> {
    profile.validate()?;
    if let WorkerIsolationProfile::HardenedOciSocket {
        socket_path: profile_sock,
        ..
    } = profile
    {
        ensure!(socket_path == Path::new(profile_sock), Error::Denied);
    }
    let scope = BiscuitAuthorizer::authorize(
        token,
        root_public_key,
        expected_tenant,
        expected_task,
        current_gate_epoch,
        "analyze",
        now_unix_secs,
    )?;

    let req = WireV1Request {
        protocol: "domain-wire/1".into(),
        task_id: scope.task_id().to_owned(),
        tenant_id: scope.tenant_id().to_owned(),
        gate_epoch: scope.gate_epoch(),
        allowed_revs: scope.allowed_revs().iter().cloned().collect(),
        payload,
    };
    let mut stream = UnixStream::connect(socket_path)?;
    stream.set_read_timeout(Some(SOCKET_IO_TIMEOUT))?;
    stream.set_write_timeout(Some(SOCKET_IO_TIMEOUT))?;
    #[cfg(target_os = "linux")]
    let (expected_uid, expected_gid) = unsafe { (libc::geteuid(), libc::getegid()) };
    #[cfg(not(target_os = "linux"))]
    let (expected_uid, expected_gid) = (0u32, 0u32);
    verify_peer_cred(&stream, expected_uid, expected_gid)?;

    send_wire_v1(&mut stream, &req)?;
    let resp: WireV1Response = recv_wire_v1(&mut stream)?;
    ensure!(resp.protocol == "domain-wire/1", Error::BadSchema);
    ProofAndCoverageGate::verify(&resp.output, &scope)?;
    Ok((scope, resp.output))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::collections::BTreeSet;
    use std::os::unix::net::UnixListener;
    use std::thread;
    use unidock_core::extensions::{
        BiscuitAuthorityClaims, BiscuitKeyPair, CoverageAccounting, IgnoredInterval,
        MAX_WORKER_RSS_BYTES, ProvDag, ProvEdge, compute_dag_merkle_sha256,
    };

    #[test]
    fn unix_socket_wire_v1_roundtrip_enforces_biscuit_and_proof_gate() {
        struct SockGuard(std::path::PathBuf);
        impl Drop for SockGuard {
            fn drop(&mut self) {
                let _ = std::fs::remove_file(&self.0);
            }
        }
        let tmp_root = Path::new("../../tmp");
        let _ = std::fs::create_dir_all(tmp_root);
        let abs_tmp_root = std::fs::canonicalize(tmp_root).unwrap();
        let sock_guard =
            SockGuard(abs_tmp_root.join(format!("xs-{}.sock", crate::nonce().unwrap())));
        let sock = sock_guard.0.clone();
        let listener = UnixListener::bind(&sock).unwrap();

        let kp = BiscuitKeyPair::generate().unwrap();
        let now = 1_700_000_000;
        let token = kp
            .mint(&BiscuitAuthorityClaims {
                tenant_id: "t_alpha".into(),
                task_id: "tsk_42".into(),
                module_family: "sample_domain".into(),
                gate_epoch: 5,
                allowed_revs: BTreeSet::from(["rev_1".into()]),
                rights: BTreeSet::from(["analyze".into()]),
                issued_at: now,
                expires_at: now + 120,
            })
            .unwrap()
            .seal_readonly()
            .unwrap();

        // Mismatched socket_path vs profile.socket_path must fail closed before connecting.
        let mismatched_profile = WorkerIsolationProfile::HardenedOciSocket {
            image_digest: format!("sha256:{}", "c".repeat(64)),
            socket_path: "/run/unidock/other.sock".into(),
            network_none: true,
            read_only_rootfs: true,
            cap_drop_all: true,
            no_new_privileges: true,
            no_sql_or_volumes: true,
            rss_limit_bytes: MAX_WORKER_RSS_BYTES,
        };
        let mismatch_err = run_isolated_domain_worker_over_unix_socket(
            &mismatched_profile,
            &sock,
            &token,
            &kp.public_key_bytes(),
            "t_alpha",
            "tsk_42",
            5,
            now + 10,
            json!({"mode": "check"}),
        )
        .unwrap_err();
        assert_eq!(Error::from_anyhow(&mismatch_err), Some(Error::Denied));

        let server = thread::spawn(move || {
            let (mut conn, _) = listener.accept().unwrap();
            let req: WireV1Request = recv_wire_v1(&mut conn).unwrap();
            assert_eq!(req.allowed_revs, vec!["rev_1".to_string()]);
            let edges = vec![ProvEdge {
                source_id: "b1".into(),
                target_id: "e1".into(),
                role: "primary_value".into(),
                address: json!({"part": "p1", "ref": "r1"}),
                source_rev: Some("rev_1".into()),
            }];
            let merkle = compute_dag_merkle_sha256(&edges);
            let resp = WireV1Response {
                protocol: "domain-wire/1".into(),
                output: DomainModuleV2Output {
                    contract_version: "domain-module/2".into(),
                    tenant_id: req.tenant_id,
                    gate_epoch: req.gate_epoch,
                    allow_corpus_scan: false,
                    max_input_scope: "explicit_rev_list_only".into(),
                    narrowing_only: true,
                    provenance_dag: ProvDag {
                        entities: vec![json!({"id": "e1"})],
                        activities: vec![json!({"id": "a1", "gate_epoch": 5})],
                        was_derived_from: edges,
                        was_invalidated_by: vec![],
                        dag_merkle_sha256: merkle,
                    },
                    coverage_accounting: CoverageAccounting {
                        source_addresses_count: 2,
                        accepted_count: 1,
                        ignored_count: 1,
                        gap_count: 0,
                        missing_addresses: vec![],
                        duplicate_addresses: vec![],
                        foreign_addresses: vec![],
                        accepted_addresses: vec!["p1:r1".into()],
                        explicitly_ignored: vec![IgnoredInterval::Single {
                            address: "p1:r2".into(),
                            reason: "blank".into(),
                        }],
                        gap_addresses: vec![],
                        balanced: true,
                    },
                    discrepancies: vec![],
                },
            };
            send_wire_v1(&mut conn, &resp).unwrap();
        });

        let profile = WorkerIsolationProfile::HardenedOciSocket {
            image_digest: format!("sha256:{}", "c".repeat(64)),
            socket_path: sock.to_string_lossy().into_owned(),
            network_none: true,
            read_only_rootfs: true,
            cap_drop_all: true,
            no_new_privileges: true,
            no_sql_or_volumes: true,
            rss_limit_bytes: MAX_WORKER_RSS_BYTES,
        };
        let (scope, out) = run_isolated_domain_worker_over_unix_socket(
            &profile,
            &sock,
            &token,
            &kp.public_key_bytes(),
            "t_alpha",
            "tsk_42",
            5,
            now + 10,
            json!({"mode": "check"}),
        )
        .unwrap();
        server.join().unwrap();
        assert_eq!(scope.tenant_id(), "t_alpha");
        assert!(out.coverage_accounting.balanced);
        // Probe must succeed without panicking regardless of kernel version.
        let _abi = probe_landlock_abi();
    }
}
