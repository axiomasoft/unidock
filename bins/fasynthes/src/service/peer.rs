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
            "binding"
        );
        Ok(Self { uid, gid, source })
    }
}
pub fn peers() -> Result<[Peer; 2]> {
    let local = Peer::parse("FS_LOCAL")?;
    let host = Peer::parse("FS_HOST")?;
    ensure!(
        local.uid != host.uid && local.source != host.source,
        "binding"
    );
    Ok([local, host])
}
pub fn identify(stream: &UnixStream) -> Result<Peer> {
    let cred = host::credentials(stream)?;
    peers()?
        .into_iter()
        .find(|p| (p.uid, p.gid) == cred)
        .context("Denied")
}

// Compatibility sender for the original two-command demo. Real senders
// supply the persisted D18 command and can query status without any body.
fn demo_command(slot: bool, key: &str, bytes: &[u8]) -> Result<HostCommand> {
    let paths: Value =
        serde_json::from_str(include_str!("../../../../adapters/host/demo-paths.json"))?;
    let path = if slot {
        paths[0].clone()
    } else {
        json!({"origin":[],"occurrence":"direct"})
    };
    Ok(serde_json::from_value(json!({
        "v":1,"delivery_key":key,"external":{"kind":"document","object_key":key,"version_key":"1",
        "occurrence":path["occurrence"]},"version_no":1,"origin":path["origin"],
        "acl":"acl","bytes":bytes.len(),"sha":hash(bytes)
    }))?)
}

pub fn client(op: &str, args: &[String]) -> Result<Value> {
    let [path, key] = args else {
        anyhow::bail!("BadSchema")
    };
    let [local, remote] = peers()?;
    let slot = unsafe { libc::getuid() } == remote.uid;
    let source = if slot { remote.source } else { local.source };
    let manifest = key.strip_prefix('@');
    let mut bytes = Vec::new();
    if op != "status" || manifest.is_none() {
        File::open(path)?.take(MAX + 1).read_to_end(&mut bytes)?;
        ensure!(bytes.len() as u64 <= MAX, "Limit");
    }
    let c: HostCommand = match manifest {
        Some(file) => serde_json::from_reader(File::open(file)?.take(65537))?,
        None => demo_command(slot, key, &bytes)?,
    };
    c.validate()?;
    if op != "status" {
        ensure!(
            c.bytes == bytes.len() as u64 && c.sha == hash(&bytes),
            "Conflict"
        );
    }
    let reply = host::exchange(
        UnixStream::connect(SOCKET)?,
        &source,
        &c,
        (op != "status").then_some(bytes.as_slice()),
        op == "lose",
    )?;
    if op != "lose" {
        let schema =
            serde_json::from_str(include_str!("../../../../adapters/host/host-response.json"))?;
        ensure!(jsonschema::is_valid(&schema, &reply), "BadSchema");
    }
    Ok(reply)
}

const GRANT: &str = "/policy/grant.sock";
fn authority() -> Policy {
    Policy::local("/authority".into())
}
fn authorize(mut socket: UnixStream) -> Result<()> {
    ensure!(host::credentials(&socket)? == (33, 33), "Denied");
    let req: Value = serde_json::from_slice(&host::frame(&mut socket, 1)?)?;
    let [local, remote] = peers()?;
    let allowed = allow(&req, &local, &remote).is_ok();
    let proof = if allowed {
        hash(req.to_string())
    } else {
        "Denied".into()
    };
    host::send(&mut socket, 4, proof.as_bytes())
}
fn allow(req: &Value, local: &Peer, remote: &Peer) -> Result<()> {
    ensure!(req[0] == local.source || req[0] == remote.source, "Denied");
    ensure!(req[3] == authority().barrier()?.0, "Denied");
    if req[1] == "ready" && req[2].is_null() {
        return Ok(());
    }
    let c: HostCommand = serde_json::from_value(req[2].clone())?;
    c.validate()?;
    ensure!(c.acl == "acl" && c.external.kind == "document", "Denied");
    if req[0] == remote.source {
        let paths: Vec<Value> =
            serde_json::from_str(&env::var("FS_ALLOWED_PATHS").unwrap_or_else(|_| {
                include_str!("../../../../adapters/host/demo-paths.json").into()
            }))?;
        ensure!(
            !c.origin.is_empty()
                && paths
                    .iter()
                    .filter(|p| p["occurrence"] == c.external.occurrence)
                    .count()
                    == 1
                && paths.contains(&json!({"occurrence":c.external.occurrence,"origin":c.origin})),
            "Denied"
        );
    } else {
        ensure!(c.origin.is_empty(), "Denied");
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
        "Denied"
    );
    authority().check_path(req[0].as_str().context("source")?, &c)
}
pub fn policy(op: &str, args: &[String]) -> Result<Value> {
    let gate = authority();
    if op == "revoke" {
        match args {
            [] => gate.revoke_51()?,
            [path] => gate.revoke(&Denial(path.clone()))?,
            _ => anyhow::bail!("BadSchema"),
        }
        return Ok(json!({"epoch":gate.barrier()?.0}));
    }
    if op == "policy-live" {
        gate.barrier()?;
        live("/policy", GRANT)?;
        return Ok(json!(true));
    }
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
                if authorize(s).is_err() {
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
