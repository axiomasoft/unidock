use super::*;
use std::io::Read;
use std::os::unix::net::UnixStream;
use unidock_io::nonce;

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

// A short key is meaningful only for a standalone direct delivery.
// The host must persist and supply the complete D18 command.
pub(super) fn direct_command(key: &str, bytes: &[u8]) -> HostCommand {
    HostCommand {
        v: 1,
        delivery_key: key.into(),
        external: ExternalRef {
            kind: "document".into(),
            object_key: key.into(),
            version_key: "1".into(),
            occurrence: "direct".into(),
        },
        version_no: 1,
        origin: vec![],
        acl: "acl".into(),
        bytes: bytes.len() as u64,
        sha: hash(bytes),
    }
}

pub fn client(op: &str, args: &[String]) -> Result<Value> {
    let [path, key] = args else {
        anyhow::bail!(Error::BadSchema)
    };
    let [local, remote] = peers()?;
    let slot = unsafe { libc::getuid() } == remote.uid;
    let source = if slot { remote.source } else { local.source };
    let manifest = key.strip_prefix('@');
    ensure!(!slot || manifest.is_some(), Error::BadSchema);
    let mut bytes = Vec::new();
    if op != "status" || manifest.is_none() {
        File::open(path)?.take(MAX + 1).read_to_end(&mut bytes)?;
        ensure!(bytes.len() as u64 <= MAX, Error::Limit);
    }
    let c: HostCommand = match manifest {
        Some(file) => serde_json::from_reader(File::open(file)?.take(65537))?,
        None => direct_command(key, &bytes),
    };
    c.validate()?;
    if op != "status" {
        ensure!(
            c.bytes == bytes.len() as u64 && c.sha == hash(&bytes),
            Error::Conflict
        );
    }
    let lose = cfg!(feature = "fault-injection") && op == "lose";
    let reply = host::exchange(
        UnixStream::connect(SOCKET)?,
        &source,
        &c,
        (op != "status").then_some(bytes.as_slice()),
        lose,
    )?;
    if !lose {
        let schema = serde_json::from_str(include_str!(
            "../../../../schemas/host/v1/host-response.json"
        ))?;
        ensure!(jsonschema::is_valid(&schema, &reply), Error::BadSchema);
    }
    Ok(reply)
}

const GRANT: &str = "/policy/grant.sock";
fn authority() -> Policy {
    Policy::local("/authority".into())
}
static REVOKE_IN_FLIGHT: AtomicBool = AtomicBool::new(false);
struct RevokeGuard;
impl Drop for RevokeGuard {
    fn drop(&mut self) {
        REVOKE_IN_FLIGHT.store(false, Ordering::Release);
    }
}

fn authorize(mut socket: UnixStream, policy: &HostPolicyConfig) -> Result<()> {
    ensure!(host::credentials(&socket)? == (33, 33), Error::Denied);
    let req: Value = serde_json::from_slice(&host::frame(&mut socket, 1)?)?;
    if req[0] == "control" && req[1] == "revoke" {
        if REVOKE_IN_FLIGHT
            .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
            .is_err()
        {
            return host::send(&mut socket, 4, b"Denied");
        }
        // Offload the exclusive flock so the accept loop can keep answering in-flight
        // Policy::acquire() probes that hold LOCK_SH on /authority/denials (avoids AB-BA deadlock).
        let guard = RevokeGuard;
        std::thread::spawn(move || {
            let _guard = guard;
            let proof = if handle_control_revoke(&req).is_ok() {
                hash(req.to_string())
            } else {
                "Denied".into()
            };
            if host::send(&mut socket, 4, proof.as_bytes()).is_err() {
                eprintln!("policy refused");
            }
        });
        return Ok(());
    }
    let [local, remote] = peers()?;
    let proof = if allow(&req, &local, &remote, policy).is_ok() {
        hash(req.to_string())
    } else {
        "Denied".into()
    };
    host::send(&mut socket, 4, proof.as_bytes())
}
fn apply_control_revoke_at(dir: &Path, req: &Value) -> Result<()> {
    ensure!(
        req.as_array().is_some_and(|a| a.len() == 5) && req[4].is_string(),
        Error::BadSchema
    );
    let raw = req[2].as_str().context(Error::BadSchema)?;
    let denial = Denial(raw.to_owned());
    denial.fields()?;
    let gate = Policy::local(dir.to_path_buf());
    let mut f = fs::OpenOptions::new()
        .append(true)
        .open(dir.join("denials"))?;
    f.lock()?;
    ensure!(req[3] == gate.barrier()?.0, Error::Denied);
    gate.revoke_with_lock(&mut f, &denial)
}
fn handle_control_revoke(req: &Value) -> Result<()> {
    apply_control_revoke_at(Path::new("/authority"), req)
}
pub(super) fn revoke_remote(denial: &Denial) -> Result<()> {
    denial.fields()?;
    let epoch = authority().barrier()?.0;
    let req = json!(["control", "revoke", denial.0, epoch, nonce()?]);
    let proof = hash(req.to_string());
    let mut socket = UnixStream::connect(GRANT)?;
    ensure!(host::credentials(&socket)? == (34, 33), Error::Denied);
    host::control(&mut socket, 1, &req)?;
    ensure!(
        host::frame(&mut socket, 4)? == proof.as_bytes(),
        Error::Denied
    );
    Ok(())
}
fn allow(req: &Value, local: &Peer, remote: &Peer, policy: &HostPolicyConfig) -> Result<()> {
    ensure!(
        req[0] == local.source || req[0] == remote.source,
        Error::Denied
    );
    ensure!(req[3] == authority().barrier()?.0, Error::Denied);
    if req[1] == "ready" && req[2].is_null() {
        return Ok(());
    }
    let c: HostCommand = serde_json::from_value(req[2].clone())?;
    c.validate()?;
    ensure!(
        policy.acls.allows(&c.acl) && c.external.kind == "document",
        Error::Denied
    );
    if req[0] == remote.source {
        ensure!(allow_remote_occurrence(policy, &c), Error::Denied);
    } else {
        ensure!(c.origin.is_empty(), Error::Denied);
    }
    let action = req[1].as_str().context("action")?;
    ensure!(
        matches!(
            action,
            "stage"
                | "status"
                | "receive"
                | "reply"
                | "build"
                | "plan"
                | "put"
                | "seal"
                | "read"
                | "snapshot"
                | "record"
                | "search"
                | "can_apply"
        ),
        Error::Denied
    );
    authority().check_path(req[0].as_str().context("source")?, &c)
}
pub fn policy(op: &str, args: &[String]) -> Result<Value> {
    let gate = authority();
    if op == "revoke" {
        match args {
            [path] => gate.revoke(&Denial(path.clone()))?,
            _ => anyhow::bail!(Error::BadSchema),
        }
        return Ok(json!({"epoch":gate.barrier()?.0}));
    }
    if op == "policy-live" {
        gate.barrier()?;
        live("/policy", GRANT)?;
        return Ok(json!(true));
    }
    let host_policy = HostPolicyConfig {
        mode: policy_mode()?,
        paths: allowed_paths()?,
        acls: allowed_acls()?,
    };
    peers()?;
    for dir in ["/policy", "/authority"] {
        fs::set_permissions(dir, fs::Permissions::from_mode(0o750))?;
    }
    let lock = File::open("/policy")?;
    lock.try_lock()?;
    for (name, data) in [("denials", String::new()), ("identity", nonce()?)] {
        let path = gate.0.join(name);
        if !path.try_exists()? {
            ensure!(
                !gate.0.join("identity").try_exists()?,
                "authority incomplete"
            );
            record(&path, data.as_bytes())?;
            fs::set_permissions(path, fs::Permissions::from_mode(0o640))?;
        }
    }
    gate.barrier()?;
    let listener = listen(GRANT)?;
    while !stopping() {
        match listener.accept() {
            Ok((s, _)) => {
                if authorize(s, &host_policy).is_err() {
                    eprintln!("policy refused")
                }
            }
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                std::thread::sleep(Duration::from_millis(5))
            }
            Err(e) => return Err(e.into()),
        }
    }
    fs::remove_file(GRANT)?;
    Ok(json!("stopped"))
}

type AllowedPaths = std::collections::BTreeMap<String, Vec<OriginStep>>;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
enum HostPolicyMode {
    #[default]
    StrictAllowlist,
    HostDirectAndAllowlist,
    HostValidatedOrigins,
}

#[derive(Clone, Debug)]
struct AllowedAcls(Vec<String>);

impl AllowedAcls {
    fn allows(&self, acl: &str) -> bool {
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
struct HostPolicyConfig {
    mode: HostPolicyMode,
    paths: AllowedPaths,
    acls: AllowedAcls,
}

fn valid_origin_chain(occurrence: &str, origin: &[OriginStep]) -> bool {
    if occurrence == "direct" || !id(occurrence) || !(1..=32).contains(&origin.len()) {
        return false;
    }
    let mut seen = std::collections::HashSet::new();
    origin
        .iter()
        .all(|step| step.valid() && seen.insert((&step.kind, &step.id, &step.version)))
}

fn allow_remote_occurrence(policy: &HostPolicyConfig, cmd: &HostCommand) -> bool {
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

fn policy_mode() -> Result<HostPolicyMode> {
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

fn allowed_acls() -> Result<AllowedAcls> {
    match env::var("FS_ALLOWED_ACLS") {
        Err(env::VarError::NotPresent) => Ok(AllowedAcls(vec!["acl".to_owned()])),
        Ok(raw) => parse_allowed_acls(&raw).context(Error::Configuration),
        Err(_) => anyhow::bail!(Error::Configuration),
    }
}

fn parse_allowed_acls(raw: &str) -> Result<AllowedAcls> {
    let entries: Vec<String> = serde_json::from_str(raw)?;
    ensure!(!entries.is_empty(), "empty allowed acls");
    let mut seen = std::collections::HashSet::new();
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

fn allowed_paths() -> Result<AllowedPaths> {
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

    #[test]
    fn control_revoke_validates_epoch_denial_and_is_idempotent() {
        let base = env::var_os("TMPDIR")
            .map(std::path::PathBuf::from)
            .unwrap_or_else(|| {
                std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../target")
            })
            .join(format!("fs-peer-revoke-{}", nonce().unwrap()));
        fs::create_dir_all(&base).unwrap();
        fs::write(base.join("denials"), b"").unwrap();

        let bad_shape = json!(["control", "revoke", "host/document/1/1", 1]);
        assert!(apply_control_revoke_at(&base, &bad_shape).is_err());

        let bad_denial = json!(["control", "revoke", "bad:id", 1, "n1"]);
        assert!(apply_control_revoke_at(&base, &bad_denial).is_err());

        let stale_epoch = json!(["control", "revoke", "host/document/1/1", 99, "n2"]);
        assert!(apply_control_revoke_at(&base, &stale_epoch).is_err());

        let valid = json!(["control", "revoke", "host/document/1/1", 1, "n3"]);
        apply_control_revoke_at(&base, &valid).unwrap();
        let gate = Policy::local(base.clone());
        assert_eq!(gate.barrier().unwrap().0, 2);

        let replay = json!(["control", "revoke", "host/document/1/1", 2, "n4"]);
        apply_control_revoke_at(&base, &replay).unwrap();
        assert_eq!(gate.barrier().unwrap().0, 2);

        let _ = fs::remove_dir_all(&base);
    }
}
