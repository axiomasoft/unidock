#![forbid(unsafe_code)]
mod error;
mod extensible;
mod host_read;
use anyhow::{Context, Result, ensure};
pub use error::{Error, ErrorDetails};
pub use extensible::*;
pub use host_read::*;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::HashSet;
/// Maximum input payload accepted by `host.ingest` and `host::hello()` (12 MiB).
pub const MAX: u64 = 12 << 20;
/// Internal storage/quota ceiling for a single original (not reachable via `host.ingest`).
pub const MAX_ORIGINAL: u64 = 16 << 20;
pub const EXPANDED: u64 = 16 << 20;
pub const RSS: u64 = 256 << 20;
pub fn sha(b: impl AsRef<[u8]>) -> Vec<u8> {
    Sha256::digest(b).to_vec()
}
pub fn hash(b: impl AsRef<[u8]>) -> String {
    hex::encode(sha(b))
}
/// Streams `r` in 64 KiB chunks into SHA-256 without buffering the entire payload in memory.
pub fn hash_reader(mut r: impl std::io::Read) -> std::io::Result<String> {
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 64 * 1024];
    loop {
        let n = r.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hex::encode(hasher.finalize()))
}

/// Incremental SHA-256 hasher for single-pass streaming I/O without buffering twice.
pub struct StreamingSha256(Sha256);

impl Default for StreamingSha256 {
    fn default() -> Self {
        Self::new()
    }
}

impl StreamingSha256 {
    pub fn new() -> Self {
        Self(Sha256::new())
    }

    pub fn update(&mut self, bytes: &[u8]) {
        self.0.update(bytes);
    }

    pub fn finalize_hex(self) -> String {
        hex::encode(self.0.finalize())
    }
}

/// Streams `v` directly into a SHA-256 hasher without allocating an intermediate JSON buffer.
pub fn hash_json(v: &Value) -> Result<String> {
    struct ShaWriter(Sha256);
    impl std::io::Write for ShaWriter {
        fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
            self.0.update(buf);
            Ok(buf.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }
    let mut w = ShaWriter(Sha256::new());
    serde_json::to_writer(&mut w, v)?;
    Ok(hex::encode(w.0.finalize()))
}

/// Counts exact compact JSON byte length of `v` without heap allocation.
pub fn json_encoded_len(v: &Value) -> Result<usize> {
    struct LenWriter(usize);
    impl std::io::Write for LenWriter {
        fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
            self.0 = self.0.saturating_add(buf.len());
            Ok(buf.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }
    let mut w = LenWriter(0);
    serde_json::to_writer(&mut w, v)?;
    Ok(w.0)
}

pub fn digest(v: &Value) -> Vec<u8> {
    sha(v.to_string())
}
pub fn id(s: &str) -> bool {
    (1..=160).contains(&s.len())
        && s.bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"_-".contains(&c))
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExternalRef {
    pub kind: String,
    pub object_key: String,
    pub version_key: String,
    pub occurrence: String,
}
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct OriginStep {
    pub kind: String,
    pub id: String,
    pub version: String,
    pub inventory: String,
    pub ordinal: u32,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HostCommand {
    pub v: u8,
    pub delivery_key: String,
    pub external: ExternalRef,
    pub version_no: i64,
    pub origin: Vec<OriginStep>,
    pub acl: String,
    pub bytes: u64,
    pub sha: String,
}
impl OriginStep {
    pub fn valid(&self) -> bool {
        [&self.kind, &self.id, &self.version, &self.inventory]
            .into_iter()
            .all(|k| id(k))
            && self.ordinal <= i32::MAX as u32
    }
}

impl HostCommand {
    pub fn validate(&self) -> Result<()> {
        self.validate_bounded(MAX)
    }
    pub fn validate_bounded(&self, limit: u64) -> Result<()> {
        let x = &self.external;
        ensure!(
            self.v == 1
                && (1..=9007199254740991).contains(&self.version_no)
                && self.bytes <= 9007199254740991
                && self.sha.len() == 64
                && self
                    .sha
                    .bytes()
                    .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()),
            Error::BadSchema
        );
        ensure!(
            [
                &self.delivery_key,
                &self.acl,
                &x.kind,
                &x.object_key,
                &x.occurrence,
                &x.version_key
            ]
            .into_iter()
            .all(|k| id(k))
                && self.origin.len() <= 32
                && (x.occurrence == "direct") == self.origin.is_empty(),
            Error::BadSchema
        );
        let mut seen = HashSet::from([(&x.kind, &x.object_key, &x.version_key)]);
        for p in &self.origin {
            ensure!(
                p.valid() && seen.insert((&p.kind, &p.id, &p.version)),
                Error::BadSchema
            );
        }
        ensure!(self.bytes <= limit.min(MAX_ORIGINAL), Error::Limit);
        Ok(())
    }
    pub fn fingerprint(&self) -> Vec<u8> {
        self.fingerprint_for("lab")
    }
    pub fn fingerprint_for(&self, source: &str) -> Vec<u8> {
        digest(&json!(["host-ingest/1", source, self]))
    }
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Envelope<T> {
    pub v: u8,
    pub id: String,
    pub op: String,
    pub payload: T,
}
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct Accepted {
    pub doc: String,
    pub rev: String,
    pub request_sha: String,
    pub replica_alive: bool,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Address<S = Selector> {
    pub v: u8,
    pub space: String,
    pub rev: String,
    pub snap: String,
    pub part: String,
    #[serde(rename = "ref")]
    pub anchor: String,
    pub selector: S,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RecordSelector {
    pub kind: String,
    pub path: [String; 1],
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Selector {
    pub cell: String,
}
pub fn coordinate(cell: &str) -> Result<(u32, u32)> {
    let letters = cell.bytes().take_while(u8::is_ascii_uppercase).count();
    ensure!((1..=3).contains(&letters), "cell");
    let col = cell[..letters]
        .bytes()
        .fold(0u32, |a, b| a * 26 + u32::from(b - 64));
    let digits = &cell[letters..];
    ensure!(
        !digits.starts_with('0') && digits.bytes().all(|b| b.is_ascii_digit()),
        "cell"
    );
    let row = digits.parse()?;
    ensure!(col <= 16384 && (1..=1048576).contains(&row), "cell");
    Ok((col, row))
}

// Anchor keys are unique within a snapshot. Preserve the v1 first-sheet namespace.
pub fn anchor(part: &str, row: u32) -> String {
    if part == "sheet1" {
        format!("row{row}")
    } else {
        format!("{part}-row{row}")
    }
}
pub fn column(mut n: u32) -> Result<String> {
    ensure!((1..=16384).contains(&n), "column");
    let mut name = String::new();
    while n > 0 {
        n -= 1;
        name.insert(0, (b'A' + (n % 26) as u8) as char);
        n /= 26;
    }
    Ok(name)
}

pub fn records(data: &Value) -> &[Value] {
    data["records"]
        .as_array()
        .map_or_else(|| std::slice::from_ref(data), Vec::as_slice)
}
pub fn ref_key(part: &str, row: &Value) -> Result<String> {
    let n = row["row"].as_u64().context("row")?;
    ensure!((1..=1048576).contains(&n), "row");
    let key = anchor(part, n as u32);
    Ok(match row["segment"].as_u64() {
        Some(i) if i > 0 => format!("{key}-s{i}"),
        _ => key,
    })
}

/// An ordered denial log. Legacy records without a source are global.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Denial(pub String);

impl Denial {
    pub fn fields(&self) -> Result<(Option<&str>, &str, &str, &str)> {
        let fields = self.0.split('/').collect::<Vec<_>>();
        ensure!(fields.iter().all(|v| id(v)), Error::Denied);
        match fields.as_slice() {
            [source, kind, key, version] => Ok((Some(source), kind, key, version)),
            [kind, key, version] => Ok((None, kind, key, version)),
            _ => anyhow::bail!(Error::Denied),
        }
    }

    pub fn check(&self, source: &str, c: &HostCommand) -> Result<()> {
        let (owner, k, x, v) = self.fields()?;
        if owner.is_none_or(|s| s == source) {
            let r = &c.external;
            ensure!(
                !(r.kind == k && r.object_key == x && r.version_key == v)
                    && !c
                        .origin
                        .iter()
                        .any(|a| a.kind == k && a.id == x && a.version == v),
                Error::Denied
            );
        }
        Ok(())
    }
}

pub fn checkpoint(entries: &[Denial]) -> (i64, String) {
    let mark = match entries {
        [] => "w1".into(),
        _ => hash(
            entries
                .iter()
                .map(|e| e.0.as_str())
                .collect::<Vec<_>>()
                .join("\n"),
        ),
    };
    (entries.len() as i64 + 1, mark)
}
