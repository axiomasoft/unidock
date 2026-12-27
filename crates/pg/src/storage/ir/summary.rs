//! Raster blob references and epoch-tracked page structural summaries with early cutoff.

use crate::*;
use unidock_core::blocks::{MAX_AFFINE_ERR_MPT, MAX_INLINE_JSON1_BYTES, MAX_RAW_BLOCK_BYTES};
use unidock_model::Error;

#[derive(Debug, Clone)]
pub struct RasterRefInput<'a> {
    pub snap: &'a str,
    pub part: &'a str,
    pub anchor_ref: &'a str,
    pub blob_sha: &'a [u8],
    pub media_type: &'a str,
    pub raw_bytes: i64,
    pub width_px: Option<i32>,
    pub height_px: Option<i32>,
    pub dpi: Option<i16>,
    pub affine_err_mpt: i32,
    pub storage_volume: &'a str,
    pub metadata: &'a Value,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PageSummaryState {
    pub summary_sha: Vec<u8>,
    pub verified_epoch: i64,
    pub changed_epoch: i64,
    pub early_cutoff: bool,
}

/// Idempotently register an out-of-line raster reference using PG 19 `ON CONFLICT ... DO SELECT`.
pub async fn upsert_raster_ref(db: &mut PgConnection, item: &RasterRefInput<'_>) -> Result<String> {
    ensure!(
        (0..=MAX_AFFINE_ERR_MPT).contains(&item.affine_err_mpt),
        Error::BadSchema
    );
    ensure!(item.raw_bytes > 0, Error::BadSchema);
    let id: String = query_scalar(
        "INSERT INTO fs.lib_ir_raster_ref(
            snap, part, anchor_ref, blob_sha, media_type, raw_bytes,
            width_px, height_px, dpi, affine_err_mpt, storage_volume, metadata
         ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
         ON CONFLICT (snap, part, anchor_ref, blob_sha) DO SELECT
         RETURNING raster_id::text",
    )
    .bind(item.snap)
    .bind(item.part)
    .bind(item.anchor_ref)
    .bind(item.blob_sha)
    .bind(item.media_type)
    .bind(item.raw_bytes)
    .bind(item.width_px)
    .bind(item.height_px)
    .bind(item.dpi)
    .bind(item.affine_err_mpt)
    .bind(item.storage_volume)
    .bind(item.metadata)
    .fetch_one(db)
    .await?;
    Ok(id)
}

/// Store a content-addressed `PageStructuralSummary` blob using PG 19 `ON CONFLICT ... DO SELECT`.
pub async fn put_summary_blob(db: &mut PgConnection, schema_v: i16, raw: &[u8]) -> Result<Vec<u8>> {
    ensure!(
        !raw.is_empty() && raw.len() <= MAX_RAW_BLOCK_BYTES,
        Error::Limit
    );
    let summary_sha = sha(raw);
    let codec = if raw.len() > MAX_INLINE_JSON1_BYTES {
        blocks::BlockCodec::Zstd1
    } else {
        blocks::BlockCodec::Json1
    };
    let body = blocks::encode_block(codec, raw)?;
    let packed_sha = sha(&body);
    let saved: Vec<u8> = query_scalar(
        "INSERT INTO fs.lib_summary_blob(summary_sha, schema_v, raw_size, codec, body, packed_sha)
         VALUES ($1, $2, $3, $4, $5, $6)
         ON CONFLICT (summary_sha) DO SELECT
         RETURNING summary_sha::bytea",
    )
    .bind(&summary_sha)
    .bind(schema_v)
    .bind(raw.len() as i32)
    .bind(codec.as_str())
    .bind(body)
    .bind(packed_sha)
    .fetch_one(db)
    .await?;
    Ok(saved)
}

/// Upsert `lib_page_summary` implementing incremental `early cutoff`:
/// if `summary_sha` matches the previous value, only `verified_epoch` advances
/// while `changed_epoch` remains unchanged.
pub async fn upsert_page_summary(
    db: &mut PgConnection,
    snap: &str,
    part: &str,
    page_no: i32,
    summary_sha: &[u8],
    input_fingerprint: &[u8],
    epoch: i64,
) -> Result<PageSummaryState> {
    let row = query(
        "INSERT INTO fs.lib_page_summary(
            snap, part, page_no, summary_sha, input_fingerprint, verified_epoch, changed_epoch
         ) VALUES ($1, $2, $3, $4, $5, $6, $6)
         ON CONFLICT (snap, part, page_no) DO UPDATE SET
            input_fingerprint = EXCLUDED.input_fingerprint,
            verified_epoch = GREATEST(fs.lib_page_summary.verified_epoch, EXCLUDED.verified_epoch),
            changed_epoch = CASE
                WHEN fs.lib_page_summary.summary_sha = EXCLUDED.summary_sha
                    THEN fs.lib_page_summary.changed_epoch
                ELSE GREATEST(fs.lib_page_summary.verified_epoch, EXCLUDED.verified_epoch)
            END,
            summary_sha = EXCLUDED.summary_sha,
            updated_at = clock_timestamp()
         RETURNING summary_sha::bytea, verified_epoch, changed_epoch",
    )
    .bind(snap)
    .bind(part)
    .bind(page_no)
    .bind(summary_sha)
    .bind(input_fingerprint)
    .bind(epoch)
    .fetch_one(db)
    .await?;
    let out_sha: Vec<u8> = row.try_get(0)?;
    let verified_epoch: i64 = row.try_get(1)?;
    let changed_epoch: i64 = row.try_get(2)?;
    Ok(PageSummaryState {
        summary_sha: out_sha,
        verified_epoch,
        changed_epoch,
        early_cutoff: changed_epoch < verified_epoch,
    })
}
