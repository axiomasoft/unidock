// Local independent authority for the offline profile.
use anyhow::{Result, ensure};
use fasynthes_core::{Permit, PolicyGate};
use fasynthes_model::*;
use serde_json::json;
use std::{
    path::PathBuf,
    time::{Duration, Instant},
};
#[derive(Clone)]
pub struct Policy(pub PathBuf, Option<String>);
impl Policy {
    pub fn local(dir: PathBuf) -> Self {
        Self(dir, None)
    }
    pub fn remote(source: &str) -> Self {
        Self("/authority".into(), Some(source.into()))
    }
    pub fn probe(&self, action: &str, command: Option<&HostCommand>) -> Result<String> {
        let source = self.1.as_deref().unwrap_or("lab");
        let req = json!([source, action, command, self.barrier()?.0, crate::nonce()?]);
        let proof = hash(req.to_string());
        if self.1.is_some() {
            let mut socket = std::os::unix::net::UnixStream::connect("/policy/grant.sock")?;
            ensure!(crate::host::credentials(&socket)? == (34, 33), "Denied");
            crate::host::control(&mut socket, 1, &req)?;
            ensure!(
                crate::host::frame(&mut socket, 4)? == proof.as_bytes(),
                "Denied"
            );
        }
        Ok(proof)
    }

    pub fn barrier(&self) -> Result<(i64, String)> {
        let data = std::fs::read_to_string(self.0.join("denials"))?;
        match data.as_str() {
            "" => Ok((1, "w1".into())),
            "document/17/51\n" => Ok((2, "w2".into())),
            _ => anyhow::bail!("Denied"),
        }
    }
    pub fn revoke_51(&self) -> Result<()> {
        use std::io::Write;
        let mut f = std::fs::OpenOptions::new()
            .append(true)
            .open(self.0.join("denials"))?;
        f.lock()?;
        ensure!(self.barrier()?.0 == 1, "Denied");
        f.write_all(b"document/17/51\n")?;
        f.sync_all()?;
        Ok(())
    }
}
impl Policy {
    pub fn library(&self) -> Result<Permit> {
        self.acquire(None, "ready")
    }
    fn acquire(&self, command: Option<&HostCommand>, action: &str) -> Result<Permit> {
        let lock = std::fs::File::open(self.0.join("denials"))?;
        lock.lock_shared()?;
        let (epoch, watermark) = self.barrier()?;
        ensure!(
            epoch == 1
                || command.is_none_or(|c| !(c
                    .origin
                    .iter()
                    .any(|a| a.kind == "document" && a.id == "17" && a.version == "51")
                    || (c.external.object_key == "17" && c.external.version_key == "51"))),
            "Denied"
        );
        let proof = self.probe(action, command)?;
        let denied_anchors = match std::fs::read_to_string(self.0.join("restricted")) {
            Ok(data) => data.lines().map(str::to_owned).collect(),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => vec![],
            Err(e) => return Err(e.into()),
        };
        Ok(Permit {
            source: self.1.clone().unwrap_or_else(|| "lab".into()),
            denied_anchors,
            epoch,
            watermark,
            proof,
            expires: Instant::now() + Duration::from_secs(4),
            barrier: Box::new(lock),
        })
    }
}

impl PolicyGate for Policy {
    fn library(&self) -> Result<Permit> {
        Policy::library(self)
    }
    fn require(&self, c: &HostCommand, action: &str) -> Result<Permit> {
        self.acquire(Some(c), action)
    }
}
