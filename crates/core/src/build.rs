//! Pure snapshot build orchestration use-case over port traits (zero SQL or subprocess deps).
use crate::{
    OriginalStore, PolicyGate,
    blocks::{BlockCodec, SegmentAssembler, bounds, packet_proof, refs},
};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use unidock_model::{Accepted, Error, HostCommand, hash, id, records};

pub trait ReaderStream {
    fn begin(&mut self, bytes: &[u8], snap: Option<&str>) -> Result<()>;
    fn receive(&mut self) -> Result<Value>;
    fn body(&mut self) -> Result<Value>;
    fn resume(&mut self, layer: &str) -> Result<()>;
    fn lease(&mut self, snap: &str, sha: &str, part: &str, fence: i64) -> Result<()>;
    fn ack(&mut self, part: &str, n: i32) -> Result<()>;
    fn finish(&mut self) -> Result<()>;
}

pub trait ReaderDriver {
    type Stream: ReaderStream;
    fn ready(&self) -> Result<Value>;
    fn probe(&self, bytes: &[u8]) -> Result<Value>;
    fn start(&self) -> Result<Self::Stream>;
}

pub struct PartLease {
    pub fence: i64,
    pub done: bool,
}

#[allow(async_fn_in_trait)]
pub trait SnapshotStore {
    async fn start(
        &mut self,
        c: &HostCommand,
        r: &Accepted,
        permit: &crate::Permit,
        spec: &Value,
    ) -> Result<(String, String)>;
    async fn mark_replica_lost(&mut self, token: &str) -> Result<()>;
    async fn plan(&mut self, snap: &str, locators: &[Value], epoch: i64) -> Result<()>;
    async fn claim(&mut self, epoch: i64, job_key: &str) -> Result<PartLease>;
    async fn prefix(&mut self, lease: &PartLease) -> Result<Vec<(String, Value)>>;
    #[allow(clippy::too_many_arguments)]
    async fn put_block(
        &mut self,
        lease: &PartLease,
        n: i32,
        codec: BlockCodec,
        raw_len: usize,
        raw_sha: &[u8],
        packed: &[u8],
        packed_sha: &[u8],
        span: &Value,
        addresses: &Value,
    ) -> Result<()>;
    async fn finish_part(
        &mut self,
        lease: &PartLease,
        proofs: &[String],
        loc: &Value,
        gap: Option<&str>,
    ) -> Result<()>;
    async fn seal(
        &mut self,
        snap: &str,
        rev: &str,
        epoch: i64,
        end: &Value,
        partial: bool,
    ) -> Result<()>;
}

pub trait BlockCompressor {
    fn encode(&self, codec: BlockCodec, raw: &[u8]) -> Result<Vec<u8>>;
}

pub trait RecordValidator {
    fn validate_record(&self, row: &Value) -> Result<()>;
}

pub struct BuildOutput {
    pub snap: String,
    pub epoch: i64,
    pub end: Value,
    pub catalog: Value,
    pub locators: Vec<Value>,
    pub bytes: Vec<u8>,
    pub collected_pages: Vec<Value>,
}

#[allow(clippy::too_many_arguments)]
pub async fn build_snapshot<S, D, C, V>(
    store: &mut S,
    driver: &D,
    files: &impl OriginalStore,
    policy: &impl PolicyGate,
    compressor: &C,
    validator: &V,
    c: &HostCommand,
    r: &Accepted,
    spec: &Value,
    codec: BlockCodec,
    extra_layers: impl FnOnce(&Value, &[Value]) -> Result<Vec<Value>>,
) -> Result<BuildOutput>
where
    S: SnapshotStore,
    D: ReaderDriver,
    C: BlockCompressor,
    V: RecordValidator,
{
    let (snap, token) = store
        .start(c, r, &policy.require(c, "build")?, spec)
        .await?;
    let bytes = match files.open(&token, c) {
        Ok(bytes) => bytes,
        Err(e) => {
            store.mark_replica_lost(&token).await?;
            return Err(e);
        }
    };
    let probe = driver.probe(&bytes)?;
    ensure!(probe["result"] == "supported", "probe");
    let mut session = driver.start()?;
    session.begin(&bytes, Some(&snap))?;
    let inv = loop {
        let msg = session.receive()?;
        if msg["op"] != "Checkpoint" {
            break msg;
        }
        session.resume(msg["layer"].as_str().context("checkpoint")?)?;
    };
    let catalog = inv["data"].clone();
    ensure!(
        inv["op"] == "Inventory"
            && catalog["format"] == probe["format"]
            && probe["evidence"] == hash(json!([c.sha, "supported", catalog]).to_string()),
        "inventory mismatch"
    );
    let locators = catalog["sheets"].as_array().context("sheets")?.clone();
    let epoch = policy.require(c, "plan")?.epoch;
    let layers = extra_layers(&catalog, &locators)?;
    let planned = [locators.as_slice(), layers.as_slice()].concat();
    store.plan(&snap, &planned, epoch).await?;

    let mut pending = None;
    let mut parts = Vec::new();
    let mut collected_pages = Vec::new();
    for (i, loc) in locators.iter().enumerate() {
        let part = loc["part"].as_str().context("part")?.to_owned();
        let msg = match pending.take() {
            Some(msg) => msg,
            None => session.receive()?,
        };
        ensure!(
            msg == json!({"op": "Part", "part": part, "ordinal": i, "locator": loc}),
            "Part"
        );
        let lease = store.claim(epoch, &format!("{snap}-{part}")).await?;
        session.lease(&snap, &c.sha, &part, lease.fence)?;
        let mut proofs = Vec::new();
        let mut gap = None;
        let prefix = store.prefix(&lease).await?;
        let mut assembler = SegmentAssembler::default();
        let mut packets = Vec::new();
        loop {
            let msg = session.receive()?;
            match msg["op"].as_str() {
                Some("Block") => {
                    let row = session.body()?;
                    let raw = serde_json::to_vec(&row)?;
                    ensure!(
                        msg["bytes"] == raw.len() && msg["sha"] == hash(&raw),
                        Error::Corrupt
                    );
                    let n = proofs.len() as i32;
                    ensure!(
                        gap.is_none() && msg["part"] == part && msg["n"] == n,
                        "block"
                    );
                    ensure!((1..=128).contains(&records(&row).len()), "size");
                    for record in records(&row) {
                        if i < layers.len() {
                            ensure!(
                                record["page"] == i + 1 && collected_pages.len() == i,
                                "page"
                            );
                            collected_pages.push(record.clone());
                        }
                        if record["segment"].is_number() {
                            let key = unidock_model::ref_key(&part, record)?;
                            if let Some((_, decoded, _)) =
                                assembler.push(&part, &key, record, false)?
                            {
                                validator.validate_record(&decoded)?;
                            }
                        } else {
                            ensure!(!assembler.in_progress(), "segment");
                            validator.validate_record(record)?;
                        }
                    }
                    let span = bounds(&row);
                    let addresses = refs(&part, &row, &span)?;
                    let p = policy.require(c, "put")?;
                    ensure!(p.epoch == epoch, Error::Denied);
                    let effective_codec = codec.select_for_write(raw.len());
                    let raw_sha_bytes = unidock_model::sha(&raw);
                    let raw_sha = hex::encode(&raw_sha_bytes);
                    let packed = compressor.encode(effective_codec, &raw)?;
                    let packed_sha_bytes = if effective_codec == BlockCodec::Json1 {
                        raw_sha_bytes.clone()
                    } else {
                        unidock_model::sha(&packed)
                    };
                    let packed_sha = hex::encode(&packed_sha_bytes);
                    if let Some((old, map)) = prefix.get(n as usize) {
                        ensure!(*old == raw_sha && *map == addresses, Error::CursorConflict);
                    } else {
                        ensure!(!lease.done, Error::CursorConflict);
                        store
                            .put_block(
                                &lease,
                                n,
                                effective_codec,
                                raw.len(),
                                &raw_sha_bytes,
                                &packed,
                                &packed_sha_bytes,
                                &span,
                                &addresses,
                            )
                            .await?;
                    }
                    packets.push(packet_proof(
                        n,
                        effective_codec,
                        &snap,
                        &part,
                        loc,
                        raw.len(),
                        &raw_sha,
                        &packed_sha,
                        &span,
                        &addresses,
                    ));
                    proofs.push(raw_sha);
                    session.ack(&part, n)?;
                }
                Some("Gap") => {
                    ensure!(msg["part"] == part && gap.is_none(), "gap");
                    let reason = msg["reason"].as_str().context("gap")?;
                    ensure!(id(reason), "gap");
                    gap = Some(reason.to_owned());
                }
                _ => {
                    pending = Some(msg);
                    break;
                }
            }
        }
        ensure!(
            !assembler.in_progress() && proofs.len() >= prefix.len(),
            Error::CursorConflict
        );
        parts.push(hash(json!([loc, proofs, gap]).to_string()));
        store
            .finish_part(&lease, &packets, loc, gap.as_deref())
            .await?;
    }
    let end = pending.context("End")?;
    ensure!(
        end["op"] == "End"
            && end["proof"] == hash(json!(parts).to_string())
            && end["inventory"] == catalog["inventory"]
            && end["count"] == locators.len()
            && end["styles"] == catalog["styles"]
            && end["strings"] == catalog["strings"],
        "End"
    );
    session.finish()?;
    Ok(BuildOutput {
        snap,
        epoch,
        end,
        catalog,
        locators,
        bytes,
        collected_pages,
    })
}
