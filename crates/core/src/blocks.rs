//! Pure block framing, addressing, proof hashing, inline blob descriptors,
//! and hardened segment reassembly (D03).
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use unidock_model::{Error, hash, records, ref_key};

pub const MAX_RAW_BLOCK_BYTES: usize = 1_048_576;
pub const MAX_PACKED_BLOCK_BYTES: usize = 1_100_000;
/// Maximum payload size permitted for newly written `json1` inline blocks.
pub const MAX_INLINE_JSON1_BYTES: usize = 2_000;
/// Maximum serialized JSON byte size for an inline `blob_ref` descriptor in `lib_block`.
pub const MAX_INLINE_DESCRIPTOR_BYTES: usize = 512;
/// Maximum allowed affine registration error in milli-points.
pub const MAX_AFFINE_ERR_MPT: i32 = 510;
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

    /// Select codec for newly written payloads: enforce `zstd1` whenever `raw_len > 2 000 B`.
    pub const fn select_for_write(self, raw_len: usize) -> Self {
        if raw_len > MAX_INLINE_JSON1_BYTES {
            Self::Zstd1
        } else {
            self
        }
    }

    /// Enforce write-time policy prohibiting new `json1` blocks above `2 000 B`.
    pub fn validate_write(self, raw_len: usize) -> Result<()> {
        ensure!(raw_len > 0 && raw_len <= MAX_RAW_BLOCK_BYTES, Error::Limit);
        ensure!(
            self != Self::Json1 || raw_len <= MAX_INLINE_JSON1_BYTES,
            Error::Limit
        );
        Ok(())
    }
}

/// Lightweight inline descriptor stored in `lib_block` when a raster or oversized
/// payload (`> 1 MiB`) is placed out-of-line in `lib_blob` + `lib_ir_raster_ref`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InlineBlobDescriptor {
    pub v: u8,
    pub kind: String,
    pub blob_sha: String,
    pub media_type: String,
    pub raw_bytes: u64,
    pub storage_volume: String,
    pub affine_err_mpt: i32,
}

/// Build and validate a compact `< 512 B` inline `blob_ref` record for `lib_block`.
pub fn build_blob_descriptor(
    blob_sha: &str,
    media_type: &str,
    raw_bytes: u64,
    storage_volume: &str,
    affine_err_mpt: i32,
) -> Result<Value> {
    ensure!(
        blob_sha.len() == 64
            && blob_sha
                .bytes()
                .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()),
        Error::BadSchema
    );
    ensure!(raw_bytes > 0, Error::BadSchema);
    ensure!(
        (0..=MAX_AFFINE_ERR_MPT).contains(&affine_err_mpt),
        Error::BadSchema
    );
    let desc = InlineBlobDescriptor {
        v: 1,
        kind: "blob_ref".to_owned(),
        blob_sha: blob_sha.to_owned(),
        media_type: media_type.to_owned(),
        raw_bytes,
        storage_volume: storage_volume.to_owned(),
        affine_err_mpt,
    };
    let val = serde_json::to_value(desc)?;
    ensure!(
        serde_json::to_vec(&val)?.len() <= MAX_INLINE_DESCRIPTOR_BYTES,
        Error::Limit
    );
    Ok(val)
}

/// Returns true if a decoded `lib_block` payload is an inline `blob_ref` descriptor.
pub fn is_blob_descriptor(val: &Value) -> bool {
    val["kind"] == "blob_ref"
        && val["v"] == 1
        && val["blob_sha"].is_string()
        && val["raw_bytes"].is_u64()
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
/// Supports archival 400 KB segments while enforcing atomic `anchor_ref`-level denials
/// and post-JSON-escaping packet size bounds.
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

    /// Atomic `pol_*` denial check at the `anchor_ref` level: if either the root
    /// anchor, the current segment key, or any `<root>-s<n>` sibling is denied,
    /// the entire logical record is denied.
    pub fn is_anchor_denied(root_key: &str, seg_key: &str, denied: &[String]) -> bool {
        if denied.is_empty() {
            return false;
        }
        let prefix = format!("{root_key}-s");
        denied.iter().any(|d| {
            d == root_key
                || d == seg_key
                || d.strip_prefix(&prefix).is_some_and(|tail| {
                    !tail.is_empty() && tail.bytes().all(|b| b.is_ascii_digit())
                })
        })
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
        let expected_key = if self.next_segment == 0 {
            self.root_key.clone()
        } else {
            format!("{}-s{}", self.root_key, self.next_segment)
        };
        ensure!(key == expected_key, Error::Corrupt);
        ensure!(
            serde_json::to_vec(record)?.len() <= MAX_RAW_BLOCK_BYTES,
            Error::Limit
        );
        self.hidden |= denied;
        ensure!(
            record["row"] == self.row
                && record["record"] == self.record_sha
                && self.next_segment < MAX_SEGMENTS
                && record["segment"] == self.next_segment
                && record["range"][0] == self.buffer.len(),
            Error::Corrupt
        );
        let fragment = record["fragment"].as_str().context(Error::Corrupt)?;
        let next_len = self
            .buffer
            .len()
            .checked_add(fragment.len())
            .ok_or_else(|| anyhow::anyhow!(Error::Limit))?;
        ensure!(next_len <= MAX_SEGMENTED_BYTES, Error::Limit);
        self.buffer
            .try_reserve(fragment.len())
            .map_err(|_| anyhow::anyhow!(Error::Limit))?;
        self.buffer.push_str(fragment);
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

        let mut bad_key = SegmentAssembler::default();
        assert!(bad_key.push("sheet1", "row1", &s0, false).is_ok());
        assert!(bad_key.push("sheet1", "row9-s1", &s1, false).is_err());
    }

    #[test]
    fn enforces_atomic_anchor_denial_and_inline_codec_policy() {
        let denied = vec!["row5-s2".to_owned()];
        assert!(SegmentAssembler::is_anchor_denied("row5", "row5", &denied));
        assert!(SegmentAssembler::is_anchor_denied(
            "row5", "row5-s1", &denied
        ));
        assert!(!SegmentAssembler::is_anchor_denied("row6", "row6", &denied));

        assert_eq!(BlockCodec::Json1.select_for_write(2000), BlockCodec::Json1);
        assert_eq!(BlockCodec::Json1.select_for_write(2001), BlockCodec::Zstd1);
        assert!(BlockCodec::Json1.validate_write(2000).is_ok());
        assert!(BlockCodec::Json1.validate_write(2001).is_err());
        assert!(BlockCodec::Zstd1.validate_write(10_000).is_ok());

        let desc =
            build_blob_descriptor(&"a".repeat(64), "image/png", 123_456, "lib_blob", 120).unwrap();
        assert!(is_blob_descriptor(&desc));
        assert!(serde_json::to_vec(&desc).unwrap().len() <= MAX_INLINE_DESCRIPTOR_BYTES);
        assert!(
            build_blob_descriptor(&"a".repeat(64), "image/png", 123_456, "lib_blob", 511).is_err()
        );
    }
}

#[cfg(kani)]
mod kani_proofs {
    use super::*;

    #[kani::proof]
    fn verify_segment_assembler_bounds() {
        let mut asm = SegmentAssembler::default();
        let seg: u8 = kani::any();
        let len: usize = kani::any();
        kani::assume(len <= 64);
        let payload = "a".repeat(len);
        let msg = json!({
            "row": 1,
            "segment": seg,
            "record": "0".repeat(64),
            "range": [0, len],
            "fragment": payload,
            "last": false
        });
        let res = asm.push("s1", "row1", &msg, false);
        if seg != 0 {
            assert!(res.is_err());
        }
    }
}
