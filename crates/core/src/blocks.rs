//! Pure block framing, addressing, proof hashing, and segment reassembly (D03).
use anyhow::{Context, Result, ensure};
use fasynthes_model::{Error, hash, records, ref_key};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

pub const MAX_RAW_BLOCK_BYTES: usize = 1_048_576;
pub const MAX_PACKED_BLOCK_BYTES: usize = 1_100_000;
pub const MAX_SEGMENTS: usize = 64;
pub const MAX_SEGMENTED_BYTES: usize = 24 << 20;

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum BlockCodec {
    #[default]
    Json1,
    Zstd1,
}

impl BlockCodec {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Json1 => "json1",
            Self::Zstd1 => "zstd1",
        }
    }
}

pub fn bounds(data: &Value) -> Value {
    if data["records"].is_array() {
        json!({"first": data["records"][0]["row"], "count": records(data).len()})
    } else if data["segment"].is_number() {
        json!({"row": data["row"], "segment": data["segment"]})
    } else {
        json!({"row": data["row"]})
    }
}

pub fn refs(part: &str, data: &Value, locator: &Value) -> Result<Value> {
    let mut keys = serde_json::Map::new();
    for row in records(data) {
        ensure!(
            keys.insert(ref_key(part, row)?, locator.clone()).is_none(),
            "duplicate anchor"
        );
    }
    ensure!(!keys.is_empty(), "empty packet");
    Ok(Value::Object(keys))
}

#[allow(clippy::too_many_arguments)]
pub fn packet_proof(
    n: i32,
    codec: BlockCodec,
    snap: &str,
    part: &str,
    loc: &Value,
    raw_len: usize,
    raw_sha: &str,
    packed_sha: &str,
    span: &Value,
    addresses: &Value,
) -> String {
    hash(
        json!([
            n,
            codec.as_str(),
            hash(json!([snap, part, loc]).to_string()),
            raw_len,
            raw_sha,
            packed_sha,
            span,
            hash(addresses.to_string())
        ])
        .to_string(),
    )
}

/// Pure state machine reassembling segmented JSON records across contiguous block entries.
#[derive(Default)]
pub struct SegmentAssembler {
    buffer: String,
    next_segment: usize,
    row: Value,
    record_sha: Value,
    root_key: String,
    hidden: bool,
}

impl SegmentAssembler {
    pub fn in_progress(&self) -> bool {
        self.next_segment > 0
    }

    pub fn push(
        &mut self,
        part: &str,
        key: &str,
        record: &Value,
        denied: bool,
    ) -> Result<Option<(String, Value, bool)>> {
        if self.next_segment == 0 {
            self.root_key = key.to_owned();
            self.row = record["row"].clone();
            self.record_sha = record["record"].clone();
            self.hidden = false;
        }
        self.hidden |= denied;
        ensure!(
            record["row"] == self.row
                && record["record"] == self.record_sha
                && self.next_segment < MAX_SEGMENTS
                && record["segment"] == self.next_segment
                && record["range"][0] == self.buffer.len(),
            Error::Corrupt
        );
        self.buffer
            .push_str(record["fragment"].as_str().context(Error::Corrupt)?);
        self.next_segment += 1;
        ensure!(
            record["range"][1] == self.buffer.len() && self.buffer.len() <= MAX_SEGMENTED_BYTES,
            Error::Limit
        );
        if record["last"] != true {
            return Ok(None);
        }
        ensure!(hash(&self.buffer) == self.record_sha, Error::Corrupt);
        let decoded: Value = serde_json::from_str(&self.buffer)?;
        ensure!(
            decoded["row"] == self.row && ref_key(part, &decoded)? == self.root_key,
            Error::Corrupt
        );
        let root = std::mem::take(&mut self.root_key);
        let was_hidden = self.hidden;
        self.buffer.clear();
        self.next_segment = 0;
        self.row = Value::Null;
        self.record_sha = Value::Null;
        self.hidden = false;
        Ok(Some((root, decoded, was_hidden)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reassembles_segmented_record_and_rejects_mismatch() {
        let full = json!({"row": 1, "text": "hello world"});
        let serialized = full.to_string();
        let digest = hash(&serialized);
        let mid = 10usize;
        let s0 = json!({
            "row": 1, "segment": 0, "record": digest,
            "range": [0, mid], "fragment": &serialized[..mid], "last": false
        });
        let s1 = json!({
            "row": 1, "segment": 1, "record": digest,
            "range": [mid, serialized.len()], "fragment": &serialized[mid..], "last": true
        });
        let mut asm = SegmentAssembler::default();
        assert!(asm.push("sheet1", "row1", &s0, false).unwrap().is_none());
        assert!(asm.in_progress());
        let (root, decoded, hidden) = asm.push("sheet1", "row1-s1", &s1, false).unwrap().unwrap();
        assert_eq!(root, "row1");
        assert_eq!(decoded, full);
        assert!(!hidden);
        assert!(!asm.in_progress());

        let mut bad_asm = SegmentAssembler::default();
        assert!(bad_asm.push("sheet1", "row1", &s0, false).is_ok());
        assert!(bad_asm.push("sheet1", "row1-s1", &s0, false).is_err());
    }
}
