use anyhow::{Result, ensure};
use fasynthes_model::*;
use serde_json::{Value, json};
use std::io::Read;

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
        ensure!(std::time::Instant::now() < self.expires, "Denied");
        Ok(())
    }
}
pub trait PolicyGate {
    fn library(&self) -> Result<Permit> {
        anyhow::bail!("Denied")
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
            ensure!(bytes.len() + n <= c.bytes as usize, "Corrupt");
            bytes.extend_from_slice(&chunk[..n]);
        }
        ensure!(
            bytes.len() == c.bytes as usize && hash(&bytes) == c.sha,
            "Corrupt"
        );
        let receipt = db
            .status(gate.require(c, "status")?, c)
            .await?
            .ok_or_else(|| anyhow::anyhow!("Conflict"))?;
        ensure!(receipt.replica_alive, "Corrupt");
        db.replay(&receipt).await?;
        return Ok(receipt);
    }
    gate.require(c, "stage")?.check()?;
    let token = db.allocate(c).await?;
    let staged = (|| {
        let bytes = store.stage(&token, input, c)?;
        let probe = worker.probe(&bytes)?;
        ensure!(
            probe["result"] == "supported"
                && probe["format"]
                    .as_str()
                    .is_some_and(|f| fasynthes_reader_api::ALL.contains(&f)),
            "{}",
            probe["result"].as_str().unwrap_or("Unavailable")
        );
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
        "Denied"
    );
    Ok(())
}
pub fn validate_answer(
    task: &Value,
    grid: &Value,
    answer: &Value,
    model: Option<&str>,
) -> Result<()> {
    ensure!(
        model == Some("mock")
            && task["targets"] == json!(["E3", "F3"])
            && task["context"] == json!(["D3"])
            && answer["job"] == task["job"]
            && answer["v"] == 1
            && answer["gaps"] == json!([]),
        "invalid"
    );
    ensure!(answer.as_object().is_some_and(|o| o.len() == 4), "invalid");
    let mut seen = std::collections::HashSet::new();
    for v in answer["items"]
        .as_array()
        .ok_or_else(|| anyhow::anyhow!("invalid"))?
    {
        let item = v["item"].as_str().unwrap_or_default();
        ensure!(
            v.as_object().is_some_and(|o| o.len() == 2)
                && matches!(item, "E3" | "F3")
                && seen.insert(item)
                && v["lexeme"].is_string()
                && grid[item]["cache"]["state"] == "present"
                && v["lexeme"] == grid[item]["cache"]["lexeme"],
            "invalid"
        );
    }
    ensure!(seen.len() == 2, "invalid");
    Ok(())
}
pub mod local;
