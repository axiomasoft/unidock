//! Reciprocal Rank Fusion (RRF `k = 60`) hybrid search SQL adapter over
//! GIN/B-tree-indexed `srch_entry_tech_ext` (`fs.ru_tech`, `code_tokens`, `confusable_key` trigrams)
//! and `srch_number_si_ext` (exact SI value & overlapping SI range).
use super::*;

const CHANNEL_LIMIT: i64 = 100;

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

    let sql = include_str!("../../sql/hybrid.sql");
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
        .bind(CHANNEL_LIMIT)
        .fetch_all(tx)
        .await?;
    Ok(rows)
}
