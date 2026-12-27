//! Structural IR node/edge persistence, subgraph traversal, and part-gap recording.

use crate::*;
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
