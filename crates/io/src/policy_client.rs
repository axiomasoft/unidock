// Local independent authority for the offline profile.
use anyhow::{Result, ensure};
use serde_json::json;
use std::{
    path::PathBuf,
    time::{Duration, Instant},
};
use unidock_core::{Permit, PolicyGate};
use unidock_model::*;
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
        self.probe_with_epoch(action, command, self.barrier()?.0)
    }

    fn probe_with_epoch(
        &self,
        action: &str,
        command: Option<&HostCommand>,
        epoch: i64,
    ) -> Result<String> {
        let source = self.1.as_deref().unwrap_or("lab");
        let req = json!([source, action, command, epoch, crate::nonce()?]);
        let proof = hash(req.to_string());
        if self.1.is_some() {
            let mut socket = std::os::unix::net::UnixStream::connect("/policy/grant.sock")?;
            ensure!(
                crate::host::credentials(&socket)? == (34, 33),
                Error::Denied
            );
            crate::host::control(&mut socket, 1, &req)?;
            ensure!(
                crate::host::frame(&mut socket, 4)? == proof.as_bytes(),
                Error::Denied
            );
        }
        Ok(proof)
    }

    pub fn entries(&self) -> Result<Vec<Denial>> {
        let data = std::fs::read_to_string(self.0.join("denials"))?;
        ensure!(data.is_empty() || data.ends_with('\n'), Error::Journal);
        data.lines()
            .map(|line| {
                let entry = Denial(line.into());
                entry.fields()?;
                Ok(entry)
            })
            .collect()
    }
    pub fn barrier(&self) -> Result<(i64, String)> {
        Ok(checkpoint(&self.entries()?))
    }
    pub fn revoke(&self, denial: &Denial) -> Result<()> {
        denial.fields()?;
        let mut f = std::fs::OpenOptions::new()
            .append(true)
            .open(self.0.join("denials"))?;
        f.lock()?;
        self.revoke_with_lock(&mut f, denial)
    }
    /// Appends `denial` to an already exclusively-locked `denials` file handle (idempotent).
    pub fn revoke_with_lock(&self, file: &mut std::fs::File, denial: &Denial) -> Result<()> {
        use std::io::Write;
        denial.fields()?;
        if !self.entries()?.contains(denial) {
            file.write_all(format!("{}\n", denial.0).as_bytes())?;
            file.sync_all()?;
        }
        Ok(())
    }
    pub fn check_path(&self, source: &str, c: &HostCommand) -> Result<()> {
        for entry in self.entries()? {
            entry.check(source, c)?;
        }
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
        let entries = self.entries()?;
        let (epoch, watermark) = checkpoint(&entries);
        let source = self.1.as_deref().unwrap_or("lab");
        if let Some(c) = command {
            for entry in &entries {
                entry.check(source, c)?;
            }
        }
        let proof = self.probe_with_epoch(action, command, epoch)?;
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
    fn uniform_search(&self, permit: &Permit) -> Result<bool> {
        permit.check()?;
        // A remote ready response cannot certify per-command approval.
        if self.1.is_some() || !permit.denied_anchors.is_empty() {
            return Ok(false);
        }
        let current = self.library()?;
        ensure!(
            current.source == permit.source
                && current.epoch == permit.epoch
                && current.watermark == permit.watermark
                && current.denied_anchors == permit.denied_anchors,
            Error::Denied
        );
        Ok(self.entries()?.is_empty())
    }

    fn library(&self) -> Result<Permit> {
        Policy::library(self)
    }
    fn require(&self, c: &HostCommand, action: &str) -> Result<Permit> {
        self.acquire(Some(c), action)
    }
}
