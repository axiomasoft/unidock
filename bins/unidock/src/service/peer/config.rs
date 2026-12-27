//! Service filesystem paths, peer credential parsing, and host policy configuration.

use super::super::*;
use std::collections::{BTreeMap, HashSet};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;

/// Centralized filesystem paths for the unidock service, policy daemon, and worker.
/// Defaults preserve the exact production container layout while allowing clean test overrides.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ServicePaths {
    pub ipc_dir: PathBuf,
    pub ipc_socket: PathBuf,
    pub journal_dir: PathBuf,
    pub originals_dir: PathBuf,
    pub authority_dir: PathBuf,
    pub policy_dir: PathBuf,
    pub policy_grant_socket: PathBuf,
    pub reader_worker: PathBuf,
    pub reader_sha: PathBuf,
    pub scratch_dir: PathBuf,
    pub pg_socket_dir: PathBuf,
}

impl Default for ServicePaths {
    fn default() -> Self {
        Self {
            ipc_dir: PathBuf::from("/ipc"),
            ipc_socket: PathBuf::from("/ipc/library.sock"),
            journal_dir: PathBuf::from("/journal"),
            originals_dir: PathBuf::from("/originals"),
            authority_dir: PathBuf::from("/authority"),
            policy_dir: PathBuf::from("/policy"),
            policy_grant_socket: PathBuf::from("/policy/grant.sock"),
            reader_worker: PathBuf::from("/reader-worker"),
            reader_sha: PathBuf::from("/reader.sha"),
            scratch_dir: PathBuf::from("/scratch"),
            pg_socket_dir: PathBuf::from("/pg"),
        }
    }
}

impl ServicePaths {
    pub fn journal_space(&self) -> PathBuf {
        self.journal_dir.join("space")
    }

    pub fn journal_denials(&self) -> PathBuf {
        self.journal_dir.join("denials")
    }

    pub fn journal_opens(&self) -> PathBuf {
        self.journal_dir.join("opens")
    }

    pub fn journal_anchor(&self) -> PathBuf {
        self.journal_dir.join("anchor.json")
    }

    pub fn originals_space(&self) -> PathBuf {
        self.originals_dir.join("space")
    }

    pub fn authority_identity(&self) -> PathBuf {
        self.authority_dir.join("identity")
    }

    pub fn authority_policy(&self) -> Policy {
        Policy::local(self.authority_dir.clone())
    }

    pub fn journal_policy(&self) -> Policy {
        Policy::local(self.journal_dir.clone())
    }
}

#[derive(Clone)]
pub struct Peer {
    pub uid: u32,
    pub gid: u32,
    pub source: String,
}

impl Peer {
    fn parse(name: &str) -> Result<Self> {
        let raw = env::var(name)?;
        let mut fields = raw.split(':');
        let uid = fields.next().context("uid")?.parse()?;
        let gid = fields.next().context("gid")?.parse()?;
        let source = fields.next().context("source")?.to_owned();
        ensure!(
            fields.next().is_none() && uid >= 1000 && gid > 0 && id(&source),
            Error::Binding
        );
        Ok(Self { uid, gid, source })
    }
}

pub fn peers() -> Result<[Peer; 2]> {
    let local = Peer::parse("FS_LOCAL")?;
    let host = Peer::parse("FS_HOST")?;
    ensure!(
        local.uid != host.uid && local.source != host.source,
        Error::Binding
    );
    Ok([local, host])
}

pub fn identify(stream: &UnixStream) -> Result<Peer> {
    let cred = host::credentials(stream)?;
    peers()?
        .into_iter()
        .find(|p| (p.uid, p.gid) == cred)
        .context(Error::Denied)
}

pub(super) type AllowedPaths = BTreeMap<String, Vec<OriginStep>>;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(super) enum HostPolicyMode {
    #[default]
    StrictAllowlist,
    HostDirectAndAllowlist,
    HostValidatedOrigins,
}

#[derive(Clone, Debug)]
pub(super) struct AllowedAcls(pub(super) Vec<String>);

impl AllowedAcls {
    pub(super) fn allows(&self, acl: &str) -> bool {
        self.0.iter().any(|pattern| {
            if let Some(prefix) = pattern.strip_suffix('*') {
                acl.starts_with(prefix)
            } else {
                acl == pattern
            }
        })
    }
}

#[derive(Clone, Debug)]
pub(super) struct HostPolicyConfig {
    pub(super) mode: HostPolicyMode,
    pub(super) paths: AllowedPaths,
    pub(super) acls: AllowedAcls,
}

pub(super) fn valid_origin_chain(occurrence: &str, origin: &[OriginStep]) -> bool {
    if occurrence == "direct" || !id(occurrence) || !(1..=32).contains(&origin.len()) {
        return false;
    }
    let mut seen = HashSet::new();
    origin
        .iter()
        .all(|step| step.valid() && seen.insert((&step.kind, &step.id, &step.version)))
}

pub(super) fn allow_remote_occurrence(policy: &HostPolicyConfig, cmd: &HostCommand) -> bool {
    let is_direct = cmd.external.occurrence == "direct" && cmd.origin.is_empty();
    let in_allowlist = policy.paths.get(&cmd.external.occurrence) == Some(&cmd.origin);
    match policy.mode {
        HostPolicyMode::StrictAllowlist => in_allowlist,
        HostPolicyMode::HostDirectAndAllowlist => is_direct || in_allowlist,
        HostPolicyMode::HostValidatedOrigins => {
            is_direct || valid_origin_chain(&cmd.external.occurrence, &cmd.origin)
        }
    }
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct HostPath {
    occurrence: String,
    origin: Vec<OriginStep>,
}

pub(super) fn policy_mode() -> Result<HostPolicyMode> {
    match env::var("FS_POLICY_MODE") {
        Err(env::VarError::NotPresent) => Ok(HostPolicyMode::StrictAllowlist),
        Ok(raw) => parse_policy_mode(&raw).context(Error::Configuration),
        Err(_) => anyhow::bail!(Error::Configuration),
    }
}

fn parse_policy_mode(raw: &str) -> Result<HostPolicyMode> {
    match raw.trim() {
        "strict_allowlist" => Ok(HostPolicyMode::StrictAllowlist),
        "host_direct_and_allowlist" => Ok(HostPolicyMode::HostDirectAndAllowlist),
        "host_validated_origins" => Ok(HostPolicyMode::HostValidatedOrigins),
        _ => anyhow::bail!("invalid host policy mode"),
    }
}

pub(super) fn allowed_acls() -> Result<AllowedAcls> {
    match env::var("FS_ALLOWED_ACLS") {
        Err(env::VarError::NotPresent) => Ok(AllowedAcls(vec!["acl".to_owned()])),
        Ok(raw) => parse_allowed_acls(&raw).context(Error::Configuration),
        Err(_) => anyhow::bail!(Error::Configuration),
    }
}

fn parse_allowed_acls(raw: &str) -> Result<AllowedAcls> {
    let entries: Vec<String> = serde_json::from_str(raw)?;
    ensure!(!entries.is_empty(), "empty allowed acls");
    let mut seen = HashSet::new();
    for entry in &entries {
        ensure!(
            !entry.is_empty() && entry != "*" && seen.insert(entry.clone()),
            "invalid allowed acl"
        );
        if let Some(prefix) = entry.strip_suffix('*') {
            ensure!(id(prefix) && !prefix.contains('*'), "invalid acl");
        } else {
            ensure!(id(entry), "invalid acl");
        }
    }
    Ok(AllowedAcls(entries))
}

pub(super) fn allowed_paths() -> Result<AllowedPaths> {
    match env::var("FS_ALLOWED_PATHS") {
        Err(env::VarError::NotPresent) => Ok(AllowedPaths::new()),
        Ok(raw) => parse_paths(&raw).context(Error::Configuration),
        Err(_) => anyhow::bail!(Error::Configuration),
    }
}

fn parse_paths(raw: &str) -> Result<AllowedPaths> {
    let mut paths = AllowedPaths::new();
    for path in serde_json::from_str::<Vec<HostPath>>(raw)? {
        ensure!(
            valid_origin_chain(&path.occurrence, &path.origin),
            "invalid host path"
        );
        ensure!(
            paths.insert(path.occurrence, path.origin).is_none(),
            "duplicate occurrence"
        );
    }
    Ok(paths)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_cmd(occurrence: &str, origin: Vec<OriginStep>, acl: &str) -> HostCommand {
        HostCommand {
            v: 1,
            delivery_key: "k1".into(),
            external: ExternalRef {
                kind: "document".into(),
                object_key: "obj1".into(),
                version_key: "v1".into(),
                occurrence: occurrence.into(),
            },
            version_no: 1,
            origin,
            acl: acl.into(),
            bytes: 1,
            sha: hash(b"x"),
        }
    }

    fn sample_origin(id_val: &str) -> OriginStep {
        OriginStep {
            kind: "bundle".into(),
            id: id_val.into(),
            version: "v".into(),
            ordinal: 2,
            inventory: "cut".into(),
        }
    }

    #[test]
    fn host_paths_require_an_unambiguous_inventory() {
        let path = json!({"occurrence":"slot","origin":[
            {"kind":"bundle","id":"box","version":"v","ordinal":2,"inventory":"cut"}
        ]});
        assert!(parse_paths("[]").unwrap().is_empty());
        assert_eq!(
            parse_paths(&json!([path]).to_string()).unwrap()["slot"].len(),
            1
        );
        assert!(parse_paths(&json!([path, path]).to_string()).is_err());
        assert!(parse_paths(r#"[{"occurrence":"slot","origin":[]}]"#).is_err());
    }

    #[test]
    fn policy_modes_and_acls_enforce_fail_closed_rules() {
        assert_eq!(
            parse_policy_mode("strict_allowlist").unwrap(),
            HostPolicyMode::StrictAllowlist
        );
        assert_eq!(
            parse_policy_mode("host_direct_and_allowlist").unwrap(),
            HostPolicyMode::HostDirectAndAllowlist
        );
        assert_eq!(
            parse_policy_mode("host_validated_origins").unwrap(),
            HostPolicyMode::HostValidatedOrigins
        );
        assert!(parse_policy_mode("allow_all").is_err());

        let acls = parse_allowed_acls(r#"["acl","namespace_*"]"#).unwrap();
        assert!(acls.allows("acl"));
        assert!(acls.allows("namespace_42"));
        assert!(!acls.allows("other"));
        for bad in [
            "[]",
            r#"[""]"#,
            r#"["*"]"#,
            r#"["a","a"]"#,
            r#"["a*b"]"#,
            r#"["tenant:*"]"#,
            r#"["bad:id"]"#,
        ] {
            assert!(parse_allowed_acls(bad).is_err(), "{bad}");
        }

        let pinned = sample_origin("box");
        let mut paths = AllowedPaths::new();
        paths.insert("slot".into(), vec![pinned.clone()]);
        let direct = sample_cmd("direct", vec![], "acl");
        let allowed_arch = sample_cmd("slot", vec![pinned.clone()], "acl");
        let dynamic_arch = sample_cmd("slot2", vec![sample_origin("zip2")], "acl");
        let dup_arch = sample_cmd("slot3", vec![pinned.clone(), pinned], "acl");

        let strict = HostPolicyConfig {
            mode: HostPolicyMode::StrictAllowlist,
            paths: paths.clone(),
            acls: acls.clone(),
        };
        assert!(!allow_remote_occurrence(&strict, &direct));
        assert!(allow_remote_occurrence(&strict, &allowed_arch));
        assert!(!allow_remote_occurrence(&strict, &dynamic_arch));

        let direct_mode = HostPolicyConfig {
            mode: HostPolicyMode::HostDirectAndAllowlist,
            paths: paths.clone(),
            acls: acls.clone(),
        };
        assert!(allow_remote_occurrence(&direct_mode, &direct));
        assert!(allow_remote_occurrence(&direct_mode, &allowed_arch));
        assert!(!allow_remote_occurrence(&direct_mode, &dynamic_arch));

        let dyn_mode = HostPolicyConfig {
            mode: HostPolicyMode::HostValidatedOrigins,
            paths,
            acls,
        };
        assert!(allow_remote_occurrence(&dyn_mode, &direct));
        assert!(allow_remote_occurrence(&dyn_mode, &dynamic_arch));
        assert!(!allow_remote_occurrence(&dyn_mode, &dup_arch));
    }
}
