use anyhow::{Result, ensure};
use serde_json::{Value, json};
use std::io::Read;
use unidock_model::*;

pub struct Permit {
    pub source: String,
    pub barrier: Box<dyn Send + Sync>,
    pub denied_anchors: Vec<String>,
    pub epoch: i64,
    pub watermark: String,
    pub proof: String,
    pub expires: std::time::Instant,
}
impl Permit {
    pub fn check(&self) -> Result<()> {
        ensure!(std::time::Instant::now() < self.expires, Error::Denied);
        Ok(())
    }
}
pub trait PolicyGate {
    /// Opt in only when the library permit guarantees that no command in
    /// the source can be denied search while the permit barrier is held.
    /// Each selected command still requires a separate search grant.
    fn uniform_search(&self, _permit: &Permit) -> Result<bool> {
        Ok(false)
    }

    fn library(&self) -> Result<Permit> {
        anyhow::bail!(Error::Denied)
    }
    fn require(&self, command: &HostCommand, action: &str) -> Result<Permit>;
}
pub trait OriginalStore {
    fn discard_staged(&self, token: &str) -> Result<()>;
    fn stage(&self, token: &str, input: &mut dyn Read, command: &HostCommand) -> Result<Vec<u8>>;
    fn open(&self, token: &str, command: &HostCommand) -> Result<Vec<u8>>;
}
pub trait Probe {
    fn probe(&self, bytes: &[u8]) -> Result<Value>;
}
#[allow(async_fn_in_trait)]
pub trait Catalog {
    async fn release_staged(&mut self, token: &str) -> Result<()>;
    async fn replay(&mut self, receipt: &Accepted) -> Result<()>;
    async fn allocate(&mut self, c: &HostCommand) -> Result<String>;
    async fn receive_bound(&mut self, p: Permit, c: &HostCommand, token: &str) -> Result<Accepted>;
    async fn status(&mut self, p: Permit, c: &HostCommand) -> Result<Option<Accepted>>;
}

#[allow(async_fn_in_trait)]
pub trait HostReader {
    async fn read_binding(&mut self, receipt: &ReadReceipt) -> Result<HostCommand>;
    async fn host_read(
        &mut self,
        p: &Permit,
        command: &HostCommand,
        request: &HostRead,
    ) -> Result<Value>;
    /// Opt-in snapshot-wide totals must come from the same authorized read.
    async fn host_read_with_summary(
        &mut self,
        _p: &Permit,
        _command: &HostCommand,
        _request: &HostRead,
    ) -> Result<Value> {
        anyhow::bail!(Error::Unavailable)
    }
}
pub async fn ingest(
    db: &mut impl Catalog,
    gate: &impl PolicyGate,
    store: &impl OriginalStore,
    worker: &impl Probe,
    c: &HostCommand,
    input: &mut dyn Read,
) -> Result<Accepted> {
    c.validate()?;
    // A replay of an already committed delivery does not need another allocation.
    // Still consume and authenticate its entire body before returning the receipt.
    if db.status(gate.require(c, "status")?, c).await?.is_some() {
        let mut bytes = Vec::with_capacity(c.bytes as usize);
        let mut chunk = vec![0; 65536];
        loop {
            let n = input.read(&mut chunk)?;
            if n == 0 {
                break;
            }
            ensure!(bytes.len() + n <= c.bytes as usize, Error::Corrupt);
            bytes.extend_from_slice(&chunk[..n]);
        }
        ensure!(
            bytes.len() == c.bytes as usize && hash(&bytes) == c.sha,
            Error::Corrupt
        );
        let receipt = db
            .status(gate.require(c, "status")?, c)
            .await?
            .ok_or_else(|| anyhow::anyhow!(Error::Conflict))?;
        ensure!(receipt.replica_alive, Error::Corrupt);
        db.replay(&receipt).await?;
        return Ok(receipt);
    }
    gate.require(c, "stage")?.check()?;
    fail_point!("coord::before_ingest_stage");
    let token = db.allocate(c).await?;
    let staged = (|| {
        let bytes = store.stage(&token, input, c)?;
        fail_point!("coord::after_ingest_stage_before_receive");
        let probe = worker.probe(&bytes)?;
        let supported = probe["result"] == "supported"
            && probe["format"]
                .as_str()
                .is_some_and(|f| unidock_reader_api::ALL.contains(&f));
        if !supported {
            let err = match probe["result"].as_str() {
                Some("limit") => Error::Limit,
                Some("encrypted") => Error::Encrypted,
                Some("ambiguous") => Error::Ambiguous,
                Some("unsupported") => Error::Unsupported,
                Some("requires_expansion") => Error::RequiresExpansion,
                _ => Error::Unavailable,
            };
            anyhow::bail!(err);
        }
        gate.require(c, "receive")
    })();
    match staged {
        // Once G1 begins, even a transport error can hide a committed replica.
        Ok(permit) => db.receive_bound(permit, c, &token).await,
        Err(error) => {
            if !error
                .downcast_ref::<std::io::Error>()
                .is_some_and(|e| e.kind() == std::io::ErrorKind::AlreadyExists)
            {
                store.discard_staged(&token)?;
                db.release_staged(&token).await?;
            }
            Err(error)
        }
    }
}

pub fn check_scope(
    kind: &str,
    crop: Option<[i64; 4]>,
    grant: [i64; 4],
    whole: bool,
    attachments: bool,
) -> Result<()> {
    let [l, t, u, v] = grant;
    ensure!(
        match (kind, crop) {
            ("OriginalPinned", None) => whole && attachments,
            ("DerivedPixels", Some([x, y, r, b])) =>
                l <= x && x < r && r <= u && t <= y && y < b && b <= v,
            ("DerivedGrid", None) => true,
            _ => false,
        },
        Error::Denied
    );
    Ok(())
}
pub mod blocks;
pub mod build;
pub mod cap_alloc;
pub mod extensions;
pub mod failpoints;
pub mod formula_audit;
pub mod hardening;
pub mod local;
pub mod net_policy;
pub mod numbers;
pub mod ocr_plan;
pub mod projection;
pub mod routing;
pub mod search_tech;
pub mod shredding;
pub mod sim;

#[cfg(test)]
mod proptest_suite;
