//! Policy grant daemon (`policy`, `policy-live`, `revoke`) and control-plane revocation handler.

use super::super::*;
use super::config::{
    HostPolicyConfig, Peer, ServicePaths, allow_remote_occurrence, allowed_acls, allowed_paths,
    peers, policy_mode,
};
use std::os::unix::net::UnixStream;
use unidock_io::nonce;

static REVOKE_IN_FLIGHT: AtomicBool = AtomicBool::new(false);

struct RevokeGuard;
impl Drop for RevokeGuard {
    fn drop(&mut self) {
        REVOKE_IN_FLIGHT.store(false, Ordering::Release);
    }
}

fn authorize(
    mut socket: UnixStream,
    policy: &HostPolicyConfig,
    paths: &ServicePaths,
) -> Result<()> {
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
        let auth_dir = paths.authority_dir.clone();
        std::thread::spawn(move || {
            let _guard = guard;
            let proof = if apply_control_revoke_at(&auth_dir, &req).is_ok() {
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
    let proof = if allow(&req, &local, &remote, policy, paths).is_ok() {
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

fn allow(
    req: &Value,
    local: &Peer,
    remote: &Peer,
    policy: &HostPolicyConfig,
    paths: &ServicePaths,
) -> Result<()> {
    let authority = paths.authority_policy();
    ensure!(
        req[0] == local.source || req[0] == remote.source,
        Error::Denied
    );
    ensure!(req[3] == authority.barrier()?.0, Error::Denied);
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
    authority.check_path(req[0].as_str().context("source")?, &c)
}

pub fn policy(op: &str, args: &[String]) -> Result<Value> {
    policy_with_paths(&ServicePaths::default(), op, args)
}

pub fn policy_with_paths(paths: &ServicePaths, op: &str, args: &[String]) -> Result<Value> {
    let gate = paths.authority_policy();
    if op == "revoke" {
        match args {
            [path] => gate.revoke(&Denial(path.clone()))?,
            _ => anyhow::bail!(Error::BadSchema),
        }
        return Ok(json!({"epoch": gate.barrier()?.0}));
    }
    if op == "policy-live" {
        gate.barrier()?;
        live(&paths.policy_dir, &paths.policy_grant_socket)?;
        return Ok(json!(true));
    }
    let host_policy = HostPolicyConfig {
        mode: policy_mode()?,
        paths: allowed_paths()?,
        acls: allowed_acls()?,
    };
    peers()?;
    for dir in [&paths.policy_dir, &paths.authority_dir] {
        fs::set_permissions(dir, fs::Permissions::from_mode(0o750))?;
    }
    let lock = File::open(&paths.policy_dir)?;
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
    let listener = listen(&paths.policy_grant_socket)?;
    while !stopping() {
        match listener.accept() {
            Ok((s, _)) => {
                if authorize(s, &host_policy, paths).is_err() {
                    eprintln!("policy refused")
                }
            }
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                std::thread::sleep(Duration::from_millis(5))
            }
            Err(e) => return Err(e.into()),
        }
    }
    fs::remove_file(&paths.policy_grant_socket)?;
    Ok(json!("stopped"))
}

#[cfg(test)]
mod tests {
    use super::*;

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
