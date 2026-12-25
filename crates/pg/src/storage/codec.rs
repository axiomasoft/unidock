use crate::*;
use unidock_core::blocks::{
    BlockCodec, MAX_INLINE_JSON1_BYTES, MAX_PACKED_BLOCK_BYTES, MAX_RAW_BLOCK_BYTES,
};
use unidock_model::Error;

const ZSTD_LEVEL: i32 = 3;

pub fn encode_block(codec: BlockCodec, raw: &[u8]) -> Result<Vec<u8>> {
    codec.validate_write(raw.len())?;
    let packed = match codec {
        BlockCodec::Json1 => {
            ensure!(raw.len() <= MAX_INLINE_JSON1_BYTES, Error::Limit);
            raw.to_vec()
        }
        BlockCodec::Zstd1 => zstd::bulk::compress(raw, ZSTD_LEVEL).map_err(|_| Error::Corrupt)?,
    };
    ensure!(
        !packed.is_empty() && packed.len() <= MAX_PACKED_BLOCK_BYTES,
        Error::Limit
    );
    Ok(packed)
}

pub fn decode_block(
    codec: &str,
    body: &[u8],
    raw_size: i32,
    raw_sha: &[u8],
    packed_sha: &[u8],
) -> Result<Vec<u8>> {
    ensure!(
        raw_size > 0
            && (raw_size as usize) <= MAX_RAW_BLOCK_BYTES
            && !body.is_empty()
            && body.len() <= MAX_PACKED_BLOCK_BYTES
            && sha(body) == packed_sha,
        Error::Corrupt
    );
    let raw = match codec {
        "json1" => {
            ensure!(
                body.len() == raw_size as usize && raw_sha == packed_sha,
                Error::Corrupt
            );
            body.to_vec()
        }
        "zstd1" => {
            let decoded =
                zstd::bulk::decompress(body, raw_size as usize).map_err(|_| Error::Corrupt)?;
            ensure!(decoded.len() == raw_size as usize, Error::Corrupt);
            decoded
        }
        _ => anyhow::bail!(Error::Corrupt),
    };
    ensure!(sha(&raw) == raw_sha, Error::Corrupt);
    Ok(raw)
}
