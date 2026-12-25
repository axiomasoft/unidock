//! PostgreSQL 19 adapters for `lib_ir_*` structural graph, append-only overlays,
//! raster blob references, and `lib_summary_*` epoch-tracked page summaries.
//! Uses PG 19 `ON CONFLICT ... DO SELECT`, `IGNORE NULLS`, and `WITH RECURSIVE ... CYCLE`.
use crate::*;
use unidock_core::blocks::{MAX_AFFINE_ERR_MPT, MAX_INLINE_JSON1_BYTES, MAX_RAW_BLOCK_BYTES};
use unidock_core::projection::{OverlayCandidate, ProjectionLayer, ResolutionStatus, ValueState};
use unidock_model::Error;

#[derive(Debug, Clone)]
pub struct IrNodeInput<'a> {
    pub snap: &'a str,
    pub part: &'a str,
    pub anchor_ref: &'a str,
    pub kind: &'a str,
    pub parent_node_id: Option<&'a str>,
    pub ordinal: i32,
    pub bbox_mpt: Option<&'a [i32]>,
    pub structural_hash: &'a [u8],
    pub attrs: &'a Value,
}

#[derive(Debug, Clone)]
pub struct IrEdgeInput<'a> {
    pub snap: &'a str,
    pub src_node_id: &'a str,
    pub dst_node_id: &'a str,
    pub relation: &'a str,
    pub method: &'a [u8],
    pub confidence_bps: i16,
    pub evidence: &'a Value,
}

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

pub async fn insert_node(db: &mut PgConnection, node: &IrNodeInput<'_>) -> Result<String> {
    let id: String = query_scalar(
        "INSERT INTO fs.lib_ir_node(
            snap, part, anchor_ref, kind, parent_node_id, ordinal, bbox_mpt, structural_hash, attrs
         ) VALUES ($1, $2, $3, $4, $5::text::uuid, $6, $7, $8, $9)
         RETURNING node_id::text",
    )
    .bind(node.snap)
    .bind(node.part)
    .bind(node.anchor_ref)
    .bind(node.kind)
    .bind(node.parent_node_id)
    .bind(node.ordinal)
    .bind(node.bbox_mpt)
    .bind(node.structural_hash)
    .bind(node.attrs)
    .fetch_one(db)
    .await?;
    Ok(id)
}

pub async fn insert_edge(db: &mut PgConnection, edge: &IrEdgeInput<'_>) -> Result<()> {
    ensure!(edge.src_node_id != edge.dst_node_id, Error::BadSchema);
    ensure!(
        (0..=10_000).contains(&edge.confidence_bps),
        Error::BadSchema
    );
    query(
        "INSERT INTO fs.lib_ir_edge(
            snap, src_node_id, dst_node_id, relation, method, confidence_bps, evidence
         ) VALUES ($1, $2::text::uuid, $3::text::uuid, $4, $5, $6, $7)
         ON CONFLICT (snap, src_node_id, dst_node_id, relation, method) DO NOTHING",
    )
    .bind(edge.snap)
    .bind(edge.src_node_id)
    .bind(edge.dst_node_id)
    .bind(edge.relation)
    .bind(edge.method)
    .bind(edge.confidence_bps)
    .bind(edge.evidence)
    .execute(db)
    .await?;
    Ok(())
}

/// Traverse structural IR graph from `root_node_id` using PG 19 `WITH RECURSIVE ... CYCLE`.
pub async fn traverse_subgraph(
    db: &mut PgConnection,
    snap: &str,
    root_node_id: &str,
    max_depth: i32,
) -> Result<Vec<(String, String, i32, bool)>> {
    ensure!((1..=64).contains(&max_depth), Error::Limit);
    let rows: Vec<(String, String, i32, bool)> = sqlx::query_as(
        "WITH RECURSIVE walk(node_id, kind, depth) AS (
            SELECT n.node_id, n.kind, 0
            FROM fs.lib_ir_node n
            WHERE n.snap = $1 AND n.node_id = $2::text::uuid
            UNION ALL
            SELECT dst.node_id, dst.kind, w.depth + 1
            FROM walk w
            JOIN fs.lib_ir_edge e ON e.snap = $1 AND e.src_node_id = w.node_id
            JOIN fs.lib_ir_node dst ON dst.snap = $1 AND dst.node_id = e.dst_node_id
            WHERE w.depth < $3
         ) CYCLE node_id SET is_cycle USING path
         SELECT node_id::text, kind, depth, is_cycle
         FROM walk
         ORDER BY depth, node_id",
    )
    .bind(snap)
    .bind(root_node_id)
    .bind(max_depth)
    .fetch_all(db)
    .await?;
    Ok(rows)
}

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

#[derive(Debug, Clone)]
pub struct AnchorInput<'a> {
    pub snap: &'a str,
    pub anchor_ref: &'a str,
    pub part: &'a str,
    pub n: i32,
    pub locator: &'a Value,
}

#[derive(Debug, Clone)]
pub struct LinkInput<'a> {
    pub src: &'a str,
    pub a: &'a str,
    pub dst: &'a str,
    pub b: &'a str,
    pub relation: &'a str,
    pub method: &'a [u8],
    pub certainty: f64,
}

/// Atomically register `fs.lib_anchor` prerequisites and commit `fs.lib_link` edges in batch.
///
/// New `fs.lib_anchor` registrations must occur while the target `lib_part` is still `pending`
/// (enforced by the `open` trigger in `007_library_tx.sql`); already-registered anchors are
/// skipped before the `BEFORE INSERT` trigger fires, while `fs.lib_link` edges referencing
/// existing anchors may be committed at any time.
pub async fn commit_anchors_and_links_batch(
    db: &mut PgConnection,
    anchors: &[AnchorInput<'_>],
    links: &[LinkInput<'_>],
) -> Result<usize> {
    for anc in anchors {
        query(
            "INSERT INTO fs.lib_anchor(snap, ref, part, n, locator)
             SELECT $1, $2, $3, $4, $5
             WHERE NOT EXISTS (
                 SELECT 1 FROM fs.lib_anchor WHERE snap = $1 AND ref = $2
             )
             ON CONFLICT (snap, ref) DO NOTHING",
        )
        .bind(anc.snap)
        .bind(anc.anchor_ref)
        .bind(anc.part)
        .bind(anc.n)
        .bind(anc.locator)
        .execute(&mut *db)
        .await?;
    }
    let mut inserted = 0usize;
    for lk in links {
        ensure!(lk.method.len() == 32, Error::BadSchema);
        ensure!(
            lk.certainty.is_finite() && (0.0..=1.0).contains(&lk.certainty),
            Error::BadSchema
        );
        let res = query(
            "INSERT INTO fs.lib_link(src, a, dst, b, relation, method, certainty)
             VALUES ($1, $2, $3, $4, $5, $6, $7::double precision::numeric)
             ON CONFLICT (src, a, dst, b, relation, method) DO NOTHING",
        )
        .bind(lk.src)
        .bind(lk.a)
        .bind(lk.dst)
        .bind(lk.b)
        .bind(lk.relation)
        .bind(lk.method)
        .bind(lk.certainty)
        .execute(&mut *db)
        .await?;
        inserted += res.rows_affected() as usize;
    }
    Ok(inserted)
}

/// Traverse `fs.lib_link` relation chains using PG 19 `WITH RECURSIVE ... CYCLE` (`depth <= 2048`).
pub async fn traverse_link_chain(
    db: &mut PgConnection,
    snap: &str,
    start_ref: &str,
    relation: &str,
    max_depth: i32,
) -> Result<Vec<(String, i32, bool)>> {
    ensure!((1..=2048).contains(&max_depth), Error::Limit);
    let rows: Vec<(String, i32, bool)> = sqlx::query_as(
        "WITH RECURSIVE chain(ref, depth) AS (
            SELECT $2::fs.ident, 0
            UNION ALL
            SELECT l.b, c.depth + 1
            FROM chain c
            JOIN fs.lib_link l
              ON l.src = $1 AND l.dst = $1 AND l.a = c.ref AND l.relation = $3
            WHERE c.depth < $4
         ) CYCLE ref SET is_cycle USING path
         SELECT ref::text, depth, is_cycle
         FROM chain
         ORDER BY depth, ref",
    )
    .bind(snap)
    .bind(start_ref)
    .bind(relation)
    .bind(max_depth)
    .fetch_all(db)
    .await?;
    Ok(rows)
}

/// Record a fail-closed `fs.lib_part` gap satisfying `blocks IS NOT NULL AND proof IS NOT NULL`.
#[allow(clippy::too_many_arguments)]
pub async fn record_part_gap(
    db: &mut PgConnection,
    snap: &str,
    part: &str,
    ordinal: i64,
    locator: &Value,
    acl: &str,
    reason: &str,
    proof: &[u8],
) -> Result<()> {
    ensure!(!reason.trim().is_empty(), Error::BadSchema);
    ensure!(proof.len() == 32, Error::BadSchema);
    query(
        "INSERT INTO fs.lib_part(snap, part, ordinal, locator, acl, state, reason, blocks, proof)
         VALUES ($1, $2, $3, $4, $5, 'gap', $6, 0, $7)
         ON CONFLICT (snap, part) DO UPDATE SET
            state = 'gap',
            reason = EXCLUDED.reason,
            blocks = 0,
            proof = EXCLUDED.proof",
    )
    .bind(snap)
    .bind(part)
    .bind(ordinal)
    .bind(locator)
    .bind(acl)
    .bind(reason)
    .bind(proof)
    .execute(db)
    .await?;
    Ok(())
}
