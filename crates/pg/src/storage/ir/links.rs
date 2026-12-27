//! Batched anchor/link commits (transactional `UNNEST`) and recursive link chain traversal.

use crate::*;
use unidock_model::Error;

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
    for lk in links {
        ensure!(lk.method.len() == 32, Error::BadSchema);
        ensure!(
            lk.certainty.is_finite() && (0.0..=1.0).contains(&lk.certainty),
            Error::BadSchema
        );
    }
    let mut tx = db.begin().await?;
    if !anchors.is_empty() {
        let snaps: Vec<&str> = anchors.iter().map(|a| a.snap).collect();
        let refs: Vec<&str> = anchors.iter().map(|a| a.anchor_ref).collect();
        let parts: Vec<&str> = anchors.iter().map(|a| a.part).collect();
        let ns: Vec<i32> = anchors.iter().map(|a| a.n).collect();
        let locators: Vec<&Value> = anchors.iter().map(|a| a.locator).collect();
        query(
            "INSERT INTO fs.lib_anchor(snap, ref, part, n, locator)
             SELECT u.snap, u.ref, u.part, u.n, u.locator
             FROM UNNEST($1::text[], $2::text[], $3::text[], $4::int4[], $5::jsonb[])
                  AS u(snap, ref, part, n, locator)
             WHERE NOT EXISTS (
                 SELECT 1 FROM fs.lib_anchor existing
                 WHERE existing.snap = u.snap AND existing.ref = u.ref
             )
             ON CONFLICT (snap, ref) DO NOTHING",
        )
        .bind(&snaps)
        .bind(&refs)
        .bind(&parts)
        .bind(&ns)
        .bind(&locators)
        .execute(&mut *tx)
        .await?;
    }
    let inserted = if !links.is_empty() {
        let srcs: Vec<&str> = links.iter().map(|l| l.src).collect();
        let a_refs: Vec<&str> = links.iter().map(|l| l.a).collect();
        let dsts: Vec<&str> = links.iter().map(|l| l.dst).collect();
        let b_refs: Vec<&str> = links.iter().map(|l| l.b).collect();
        let rels: Vec<&str> = links.iter().map(|l| l.relation).collect();
        let methods: Vec<&[u8]> = links.iter().map(|l| l.method).collect();
        let certs: Vec<f64> = links.iter().map(|l| l.certainty).collect();
        let res = query(
            "INSERT INTO fs.lib_link(src, a, dst, b, relation, method, certainty)
             SELECT u.src, u.a, u.dst, u.b, u.relation, u.method, u.certainty::numeric
             FROM UNNEST(
                 $1::text[], $2::text[], $3::text[], $4::text[],
                 $5::text[], $6::bytea[], $7::float8[]
             ) AS u(src, a, dst, b, relation, method, certainty)
             ON CONFLICT (src, a, dst, b, relation, method) DO NOTHING",
        )
        .bind(&srcs)
        .bind(&a_refs)
        .bind(&dsts)
        .bind(&b_refs)
        .bind(&rels)
        .bind(&methods)
        .bind(&certs)
        .execute(&mut *tx)
        .await?;
        res.rows_affected() as usize
    } else {
        0
    };
    tx.commit().await?;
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
