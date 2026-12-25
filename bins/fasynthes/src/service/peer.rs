use super::*;
use fasynthes_io::nonce;
use std::io::Read;
use std::os::unix::net::UnixStream;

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
fn authorize(mut socket: UnixStream, paths: &AllowedPaths) -> Result<()> {
    ensure!(host::credentials(&socket)? == (33, 33), Error::Denied);
    let req: Value = serde_json::from_slice(&host::frame(&mut socket, 1)?)?;
    let [local, remote] = peers()?;
    let allowed = allow(&req, &local, &remote, paths).is_ok();
    let proof = if allowed {
        hash(req.to_string())
    } else {
        "Denied".into()
    };
    host::send(&mut socket, 4, proof.as_bytes())
}
fn allow(req: &Value, local: &Peer, remote: &Peer, paths: &AllowedPaths) -> Result<()> {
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
        c.acl == "acl" && c.external.kind == "document",
        Error::Denied
    );
    if req[0] == remote.source {
        ensure!(
            paths.get(&c.external.occurrence) == Some(&c.origin),
            Error::Denied
        );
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
    let paths = allowed_paths()?;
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
                if authorize(s, &paths).is_err() {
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

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct HostPath {
    occurrence: String,
    origin: Vec<OriginStep>,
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
        let mut seen = std::collections::HashSet::new();
        ensure!(
            id(&path.occurrence)
                && path.occurrence != "direct"
                && (1..=32).contains(&path.origin.len())
                && path
                    .origin
                    .iter()
                    .all(|a| a.valid() && seen.insert((&a.kind, &a.id, &a.version))),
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
}
