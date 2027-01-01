//! Reciprocal Rank Fusion (RRF `k = 60`) hybrid search SQL adapter over
//! GIN/B-tree-indexed `srch_entry_tech_ext` (`fs.ru_tech`, `code_tokens`, `confusable_key` trigrams)
//! and `srch_number_si_ext` (exact SI value & overlapping SI range).
use super::*;

pub(super) async fn query_hybrid(
    tx: &mut PgConnection,
    scope: &Scope,
    q: &index::Lookup,
    last: &(String, String, i32),
    snaps: &[&String],
    denied_anchors: &[String],
) -> Result<Vec<sqlx::postgres::PgRow>> {
    let trgm_thr = q.trigram_threshold.unwrap_or(0.25).clamp(0.05, 1.0);
    let q_confusable = unidock_core::search_tech::confusable_key(&q.term);
    let q_codes = unidock_core::search_tech::extract_code_tokens(&q.term);
    let si_first = unidock_core::search_tech::extract_numbers_with_si(&q.term)
        .into_iter()
        .next();
    let numeric_term = si_first.as_ref().map(|(n, _)| n.value.clone());
    let si_dim = si_first
        .as_ref()
        .filter(|(_, s)| s.si_dimension != "dimensionless")
        .map(|(_, s)| s.si_dimension.to_owned());
    let si_low = si_first.as_ref().map(|(_, s)| s.si_range_low.clone());
    let si_high = si_first.as_ref().map(|(_, s)| s.si_range_high.clone());

    let (_, trgm_q): (String, String) = sqlx::query_as(
        "SELECT set_config('pg_trgm.word_similarity_threshold', $1::text, true), fs.trgm_key($2)",
    )
    .bind(format!("{trgm_thr:.4}"))
    .bind(&q_confusable)
    .fetch_one(&mut *tx)
    .await?;

    // Drive every RRF channel directly off its GIN/B-tree index, then apply
    // readable() and anchor denial filtering only on the small fused candidate set.
    let sql = "
        WITH scope_snaps AS MATERIALIZED (
            SELECT m.entry_gen AS gen, m.snap
            FROM srch_index_member m
            WHERE m.gen = $1 AND m.snap = ANY($3::text[])
        ),
        fts AS (
            SELECT snap, ref, fragment,
                   row_number() OVER (ORDER BY score DESC, snap, ref, fragment) AS rk
            FROM (
                SELECT e.snap, e.ref, e.fragment,
                       ts_rank_cd(e.ts_ru_tech, websearch_to_tsquery('fs.ru_tech'::regconfig, $9)) AS score
                FROM fs.srch_entry_tech_ext e
                JOIN scope_snaps s ON s.gen = e.gen AND s.snap = e.snap
                WHERE $9 <> '' AND e.ts_ru_tech @@ websearch_to_tsquery('fs.ru_tech'::regconfig, $9)
                ORDER BY score DESC, e.snap, e.ref, e.fragment
                LIMIT 100
            ) f
        ),
        trgm AS (
            SELECT snap, ref, fragment,
                   row_number() OVER (ORDER BY sim DESC, snap, ref, fragment) AS rk
            FROM (
                SELECT e.snap, e.ref, e.fragment,
                       fs.word_similarity($15, e.trgm_norm) AS sim
                FROM fs.srch_entry_tech_ext e
                JOIN scope_snaps s ON s.gen = e.gen AND s.snap = e.snap
                WHERE $15 <> ''
                  AND $15 OPERATOR(fs.<%) e.trgm_norm
                ORDER BY sim DESC, e.snap, e.ref, e.fragment
                LIMIT 100
            ) g
        ),
        codes AS (
            SELECT snap, ref, fragment,
                   row_number() OVER (ORDER BY snap, ref, fragment) AS rk
            FROM (
                SELECT e.snap, e.ref, e.fragment
                FROM fs.srch_entry_tech_ext e
                JOIN scope_snaps s ON s.gen = e.gen AND s.snap = e.snap
                WHERE cardinality($10::text[]) > 0
                  AND e.code_tokens && $10::text[]
                ORDER BY e.snap, e.ref, e.fragment
                LIMIT 100
            ) c
        ),
        nums AS (
            SELECT snap, ref, fragment, 1 AS rk
            FROM (
                SELECT n.snap, n.ref, n.fragment
                FROM srch_observation_number n
                JOIN scope_snaps s ON s.gen = n.gen AND s.snap = n.snap
                WHERE $11::text IS NOT NULL AND n.value = $11::numeric
                UNION
                SELECT si.snap, si.ref, si.fragment
                FROM fs.srch_number_si_ext si
                JOIN scope_snaps s ON s.gen = si.gen AND s.snap = si.snap
                WHERE $12::text IS NOT NULL
                  AND $13::text IS NOT NULL
                  AND $14::text IS NOT NULL
                  AND si.si_dimension = $12
                  AND si.si_range_low <= $14::numeric
                  AND si.si_range_high >= $13::numeric
                ORDER BY 1,2,3
                LIMIT 100
            ) u
        ),
        fused AS (
            SELECT snap, ref, fragment,
                   sum(score)::float8 AS rank
            FROM (
                SELECT snap, ref, fragment, 1.0 / (60.0 + rk) AS score FROM fts
                UNION ALL
                SELECT snap, ref, fragment, 1.0 / (60.0 + rk) AS score FROM trgm
                UNION ALL
                SELECT snap, ref, fragment, 2.0 / (60.0 + rk) AS score FROM codes
                UNION ALL
                SELECT snap, ref, fragment, 1.0 AS score FROM nums
            ) parts
            GROUP BY snap, ref, fragment
        )
        SELECT t.snap::text, t.ref::text, t.fragment, t.mapping, t.body, f.rank
        FROM fused f
        JOIN scope_snaps s ON s.snap = f.snap
        JOIN srch_entry t
          ON t.gen = s.gen AND t.snap = f.snap AND t.ref = f.ref AND t.fragment = f.fragment
        JOIN lib_anchor a ON a.snap = t.snap AND a.ref = t.ref
        WHERE ($6::int<0 OR (-f.rank, t.snap, t.ref, t.fragment) > (
            SELECT -rank,snap,ref,fragment FROM fused
            WHERE (snap,ref,fragment)=($4::text,$5::text,$6)))
          AND readable(t.snap, t.ref)
          AND (cardinality($8::text[]) = 0 OR NOT EXISTS(
              SELECT FROM jsonb_array_elements(t.mapping->'ranges') v
              WHERE v->'address'->>'ref' = ANY($8::text[]) OR EXISTS(
                  SELECT FROM unnest($8::text[]) denied
                  WHERE starts_with(denied, (v->'address'->>'ref') || '-s')
              )
          ))
        ORDER BY f.rank DESC, t.snap, t.ref, t.fragment
        LIMIT $7";
    let rows = query(sql)
        .bind(scope.generation)
        .bind(&q.term)
        .bind(snaps)
        .bind(&last.0)
        .bind(&last.1)
        .bind(last.2)
        .bind(q.limit + 1)
        .bind(denied_anchors)
        .bind(&q_confusable)
        .bind(&q_codes)
        .bind(numeric_term)
        .bind(si_dim)
        .bind(si_low)
        .bind(si_high)
        .bind(&trgm_q)
        .fetch_all(tx)
        .await?;
    Ok(rows)
}
