//! Append-only IR overlay adapters and PG 19 `IGNORE NULLS` projection queries.

use crate::*;
use unidock_core::projection::{OverlayCandidate, ProjectionLayer, ResolutionStatus, ValueState};
use unidock_model::Error;

#[allow(clippy::too_many_arguments)]
pub async fn append_overlay(
    db: &mut PgConnection,
    snap: &str,
    part: &str,
    anchor_ref: &str,
    selector_hash: &[u8],
    address: &Value,
    candidate: &OverlayCandidate,
    evidence: &Value,
) -> Result<String> {
    candidate.validate()?;
    let method_bytes = hex::decode(&candidate.method)?;
    let id: String = query_scalar(
        "INSERT INTO fs.lib_ir_overlay(
            snap, overlay_id, part, anchor_ref, selector_hash, address,
            layer, layer_flags, value_state, raw_text, canonical_decimal,
            calibrated_conf_bps, resolution_status, author_error_flag,
            reporter, reviewer, method, evidence, supersedes_overlay_id
         ) VALUES (
            $1, $2::text::uuid, $3, $4, $5, $6,
            $7, $8, $9, $10, $11,
            $12, $13, $14,
            $15, $16, $17, $18, $19::text::uuid
         ) RETURNING overlay_id::text",
    )
    .bind(snap)
    .bind(&candidate.overlay_id)
    .bind(part)
    .bind(anchor_ref)
    .bind(selector_hash)
    .bind(address)
    .bind(candidate.layer.as_str())
    .bind(&candidate.layer_flags)
    .bind(candidate.value_state.as_str())
    .bind(&candidate.raw_text)
    .bind(&candidate.canonical_decimal)
    .bind(candidate.calibrated_conf_bps as i16)
    .bind(candidate.resolution_status.as_str())
    .bind(candidate.author_error_flag)
    .bind(&candidate.reporter)
    .bind(&candidate.reviewer)
    .bind(method_bytes)
    .bind(evidence)
    .bind(&candidate.supersedes_overlay_id)
    .fetch_one(db)
    .await?;
    Ok(id)
}

fn row_to_candidate(r: &sqlx::postgres::PgRow) -> Result<OverlayCandidate> {
    let layer_raw: String = r.try_get(1)?;
    let state_raw: String = r.try_get(3)?;
    let status_raw: String = r.try_get(7)?;
    let conf: i16 = r.try_get(6)?;
    ensure!((0..=10_000).contains(&conf), Error::Corrupt);
    Ok(OverlayCandidate {
        overlay_id: r.try_get(0)?,
        layer: ProjectionLayer::parse(&layer_raw)?,
        layer_flags: r.try_get(2)?,
        value_state: ValueState::parse(&state_raw)?,
        raw_text: r.try_get(4)?,
        canonical_decimal: r.try_get(5)?,
        calibrated_conf_bps: conf as u16,
        resolution_status: ResolutionStatus::parse(&status_raw)?,
        author_error_flag: r.try_get(8)?,
        reporter: r.try_get(9)?,
        reviewer: r.try_get(10)?,
        method: r.try_get(11)?,
        supersedes_overlay_id: r.try_get(12)?,
    })
}

pub async fn load_overlays_for_anchor(
    db: &mut PgConnection,
    snap: &str,
    anchor_ref: &str,
    selector_hash: &[u8],
) -> Result<Vec<OverlayCandidate>> {
    let rows = query(
        "SELECT overlay_id::text, layer, layer_flags, value_state, raw_text, canonical_decimal,
                calibrated_conf_bps, resolution_status, author_error_flag,
                reporter::text, reviewer::text, encode(method, 'hex'), supersedes_overlay_id::text
         FROM fs.lib_ir_overlay
         WHERE snap = $1 AND anchor_ref = $2 AND selector_hash = $3
         ORDER BY overlay_id DESC",
    )
    .bind(snap)
    .bind(anchor_ref)
    .bind(selector_hash)
    .fetch_all(db)
    .await?;
    rows.iter().map(row_to_candidate).collect()
}

pub async fn load_overlays_for_snapshot(
    db: &mut PgConnection,
    snap: &str,
) -> Result<Vec<(String, Vec<u8>, OverlayCandidate)>> {
    let rows = query(
        "SELECT overlay_id::text, layer, layer_flags, value_state, raw_text, canonical_decimal,
                calibrated_conf_bps, resolution_status, author_error_flag,
                reporter::text, reviewer::text, encode(method, 'hex'), supersedes_overlay_id::text,
                anchor_ref::text, selector_hash::bytea
         FROM fs.lib_ir_overlay
         WHERE snap = $1
         ORDER BY anchor_ref, selector_hash, overlay_id DESC",
    )
    .bind(snap)
    .fetch_all(db)
    .await?;
    let mut out = Vec::with_capacity(rows.len());
    for r in &rows {
        let anchor_ref: String = r.try_get(13)?;
        let selector_hash: Vec<u8> = r.try_get(14)?;
        out.push((anchor_ref, selector_hash, row_to_candidate(r)?));
    }
    Ok(out)
}

/// Resolve latest non-null canonical decimal per anchor using PG 19 `LAST_VALUE ... IGNORE NULLS`.
pub async fn latest_non_null_decimal_by_anchor(
    db: &mut PgConnection,
    snap: &str,
) -> Result<Vec<(String, Option<String>)>> {
    let rows: Vec<(String, Option<String>)> = sqlx::query_as(
        "SELECT DISTINCT anchor_ref::text,
                last_value(canonical_decimal) IGNORE NULLS OVER (
                    PARTITION BY anchor_ref
                    ORDER BY overlay_id
                    ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
                )
         FROM fs.lib_ir_overlay
         WHERE snap = $1 AND layer <> 'revoked'
         ORDER BY anchor_ref::text",
    )
    .bind(snap)
    .fetch_all(db)
    .await?;
    Ok(rows)
}
