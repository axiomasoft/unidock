//! Host client command submission and remote revocation RPC client.

use super::super::*;
use super::config::{ServicePaths, peers};
use std::io::Read;
use std::os::unix::net::UnixStream;
use std::sync::OnceLock;
use unidock_io::nonce;

static HOST_RESPONSE_SCHEMA: OnceLock<jsonschema::Validator> = OnceLock::new();

pub(in crate::service) fn host_response_validator() -> &'static jsonschema::Validator {
    HOST_RESPONSE_SCHEMA.get_or_init(|| {
        let schema: Value = serde_json::from_str(include_str!(
            "../../../../../schemas/host/v1/host-response.json"
        ))
        .expect("host-response schema json");
        jsonschema::validator_for(&schema).expect("host-response validator")
    })
}

// A short key is meaningful only for a standalone direct delivery.
// The host must persist and supply the complete D18 command.
pub(in crate::service) fn direct_command(key: &str, bytes: &[u8]) -> HostCommand {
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
    client_with_paths(&ServicePaths::default(), op, args)
}

pub fn client_with_paths(paths: &ServicePaths, op: &str, args: &[String]) -> Result<Value> {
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
        UnixStream::connect(&paths.ipc_socket)?,
        &source,
        &c,
        (op != "status").then_some(bytes.as_slice()),
        lose,
    )?;
    if !lose {
        ensure!(host_response_validator().is_valid(&reply), Error::BadSchema);
    }
    Ok(reply)
}

pub(in crate::service) fn revoke_remote_with_paths(
    paths: &ServicePaths,
    denial: &Denial,
) -> Result<()> {
    denial.fields()?;
    let epoch = paths.authority_policy().barrier()?.0;
    let req = json!(["control", "revoke", denial.0, epoch, nonce()?]);
    let proof = hash(req.to_string());
    let mut socket = UnixStream::connect(&paths.policy_grant_socket)?;
    ensure!(host::credentials(&socket)? == (34, 33), Error::Denied);
    host::control(&mut socket, 1, &req)?;
    ensure!(
        host::frame(&mut socket, 4)? == proof.as_bytes(),
        Error::Denied
    );
    Ok(())
}
