//! Isolated worker runner profiles (Barrier 3) for `DomainModule v2`.
//!
//! Covers:
//! - Hardened OCI container over Unix socket Wire v1 (`--network none`, `--read-only`,
//!   `--cap-drop ALL`, `no-new-privileges`, zero SQL credentials or host volumes).
//! - Linux `Landlock ABI >= 6 + seccomp-bpf + cgroup v2`.
//! - Pure-Rust `WASI 0.3` Component Model (`Wasmtime >= 48.0.11`, CVE-2026-156176 patch floor).

use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};
use unidock_model::Error;

pub const MAX_WORKER_RSS_BYTES: u64 = 256 * 1024 * 1024;
pub const MIN_LANDLOCK_ABI: u32 = 6;
pub const MIN_WASMTIME_VERSION: (u32, u32, u32) = (48, 0, 11);

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum WorkerIsolationProfile {
    HardenedOciSocket {
        image_digest: String,
        socket_path: String,
        network_none: bool,
        read_only_rootfs: bool,
        cap_drop_all: bool,
        no_new_privileges: bool,
        no_sql_or_volumes: bool,
        rss_limit_bytes: u64,
    },
    LandlockSeccompCgroup {
        min_landlock_abi: u32,
        seccomp_enabled: bool,
        cgroup_v2_enforced: bool,
        rss_limit_bytes: u64,
    },
    Wasi03Component {
        wasmtime_version: String,
        component_sha256: String,
        wasi_version: String,
        rss_limit_bytes: u64,
    },
}

fn parse_semver3(ver: &str) -> Option<(u32, u32, u32)> {
    let mut parts = ver.trim().split('.');
    let major = parts.next()?.parse().ok()?;
    let minor = parts.next()?.parse().ok()?;
    let patch_raw = parts.next()?;
    let patch_digits: String = patch_raw.chars().take_while(char::is_ascii_digit).collect();
    let patch = patch_digits.parse().ok()?;
    Some((major, minor, patch))
}

impl WorkerIsolationProfile {
    pub fn validate(&self) -> Result<()> {
        match self {
            Self::HardenedOciSocket {
                image_digest,
                socket_path,
                network_none,
                read_only_rootfs,
                cap_drop_all,
                no_new_privileges,
                no_sql_or_volumes,
                rss_limit_bytes,
            } => {
                ensure!(
                    image_digest.starts_with("sha256:") && image_digest.len() == 71,
                    Error::BadSchema
                );
                ensure!(socket_path.starts_with('/'), Error::BadSchema);
                ensure!(
                    *network_none
                        && *read_only_rootfs
                        && *cap_drop_all
                        && *no_new_privileges
                        && *no_sql_or_volumes,
                    Error::Denied
                );
                ensure!(
                    *rss_limit_bytes > 0 && *rss_limit_bytes <= MAX_WORKER_RSS_BYTES,
                    Error::Limit
                );
                Ok(())
            }
            Self::LandlockSeccompCgroup {
                min_landlock_abi,
                seccomp_enabled,
                cgroup_v2_enforced,
                rss_limit_bytes,
            } => {
                ensure!(*min_landlock_abi >= MIN_LANDLOCK_ABI, Error::Denied);
                ensure!(*seccomp_enabled && *cgroup_v2_enforced, Error::Denied);
                ensure!(
                    *rss_limit_bytes > 0 && *rss_limit_bytes <= MAX_WORKER_RSS_BYTES,
                    Error::Limit
                );
                Ok(())
            }
            Self::Wasi03Component {
                wasmtime_version,
                component_sha256,
                wasi_version,
                rss_limit_bytes,
            } => {
                ensure!(wasi_version == "0.3", Error::BadSchema);
                ensure!(
                    component_sha256.len() == 64
                        && component_sha256.bytes().all(|b| b.is_ascii_hexdigit()),
                    Error::BadSchema
                );
                let parsed = parse_semver3(wasmtime_version).ok_or(Error::BadSchema)?;
                ensure!(parsed >= MIN_WASMTIME_VERSION, Error::Denied);
                ensure!(
                    *rss_limit_bytes > 0 && *rss_limit_bytes <= MAX_WORKER_RSS_BYTES,
                    Error::Limit
                );
                Ok(())
            }
        }
    }

    /// Builds hardened OCI CLI arguments after strict profile validation.
    pub fn build_oci_args(&self) -> Result<Vec<String>> {
        self.validate()?;
        match self {
            Self::HardenedOciSocket {
                image_digest,
                socket_path,
                rss_limit_bytes,
                ..
            } => Ok(vec![
                "run".into(),
                "--rm".into(),
                "--network".into(),
                "none".into(),
                "--read-only".into(),
                "--cap-drop".into(),
                "ALL".into(),
                "--security-opt".into(),
                "no-new-privileges".into(),
                "--memory".into(),
                rss_limit_bytes.to_string(),
                "--mount".into(),
                format!("type=bind,source={socket_path},target=/ipc/worker.sock"),
                image_digest.clone(),
            ]),
            _ => Err(anyhow::anyhow!(Error::BadSchema)),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_all_three_isolation_profiles() {
        let oci = WorkerIsolationProfile::HardenedOciSocket {
            image_digest: format!("sha256:{}", "a".repeat(64)),
            socket_path: "/run/unidock/ext.sock".into(),
            network_none: true,
            read_only_rootfs: true,
            cap_drop_all: true,
            no_new_privileges: true,
            no_sql_or_volumes: true,
            rss_limit_bytes: MAX_WORKER_RSS_BYTES,
        };
        let args = oci.build_oci_args().unwrap();
        assert!(args.contains(&"none".into()));
        assert!(args.contains(&"no-new-privileges".into()));

        let ll = WorkerIsolationProfile::LandlockSeccompCgroup {
            min_landlock_abi: 6,
            seccomp_enabled: true,
            cgroup_v2_enforced: true,
            rss_limit_bytes: MAX_WORKER_RSS_BYTES,
        };
        assert!(ll.validate().is_ok());

        let wasi_ok = WorkerIsolationProfile::Wasi03Component {
            wasmtime_version: "48.0.11".into(),
            component_sha256: "b".repeat(64),
            wasi_version: "0.3".into(),
            rss_limit_bytes: 64 * 1024 * 1024,
        };
        assert!(wasi_ok.validate().is_ok());

        let wasi_vuln = WorkerIsolationProfile::Wasi03Component {
            wasmtime_version: "48.0.10".into(),
            component_sha256: "b".repeat(64),
            wasi_version: "0.3".into(),
            rss_limit_bytes: 64 * 1024 * 1024,
        };
        assert!(wasi_vuln.validate().is_err());

        let too_big_rss = WorkerIsolationProfile::LandlockSeccompCgroup {
            min_landlock_abi: 6,
            seccomp_enabled: true,
            cgroup_v2_enforced: true,
            rss_limit_bytes: MAX_WORKER_RSS_BYTES + 1,
        };
        assert!(too_big_rss.validate().is_err());
    }
}
