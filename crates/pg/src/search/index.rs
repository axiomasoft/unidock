use super::*;
use projection::MAX_QUERY;
use unidock_model::Error;

#[derive(Serialize, Deserialize, Clone, Copy, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Mode {
    Literal,
    FullText,
    Russian,
    Trigram,
    Numeric,
    Hybrid,
}

#[derive(Serialize, Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Lookup {
    pub term: String,
    pub mode: Mode,
    pub tag: Option<[String; 2]>,
    pub limit: i32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub min_value: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_value: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trigram_threshold: Option<f64>,
    #[serde(default)]
    pub ranked: bool,
    #[serde(default)]
    pub include_chunks: bool,
}

impl Library<'_> {
    pub async fn lookup(
        &self,
        db: &mut PgConnection,
        q: &Lookup,
        cursor: Option<&str>,
    ) -> Result<Value> {
        ensure!(
            !q.term.is_empty()
                && q.term.len() <= MAX_QUERY
                && !q.term.contains('\0')
                && (1..=50).contains(&q.limit)
                && q.tag.iter().flatten().all(|v| id(v)),
            Error::BadSchema
        );
        let fp = digest(&json!(["lookup/1", q]));
        let page = self.page(db, q, cursor, &fp).await?;
        let approved = if page.is_none() {
            self.authorize_search(db).await?
        } else {
            ApprovedCommands::new()
        };
        let mut tx = db.begin().await?;
        let scope = if let Some(page) = page {
            page.recheck(&mut tx, self.permit).await?
        } else {
            self.scope(&mut tx, &approved, q.tag.as_ref()).await?
        };
        let mut last = page::after(&mut tx, cursor, &scope.fingerprint, &fp).await?;
        let snaps: Vec<_> = scope.current.keys().collect();
        let (rows, use_rank) = if matches!(q.mode, Mode::Literal | Mode::FullText) && !q.ranked {
            let sql = page::predicate(q.mode);
            let statement = include_str!("../../sql/lookup.sql").replace("/*match*/", sql);
            let rows = query(&statement)
                .bind(scope.generation)
                .bind(match q.mode {
                    Mode::Literal => q.term.clone(),
                    Mode::FullText => q.term.to_lowercase(),
                    _ => unreachable!(),
                })
                .bind(&snaps)
                .bind(&last.0)
                .bind(&last.1)
                .bind(last.2)
                .bind(q.limit + 1)
                .bind(&self.permit.denied_anchors)
                .fetch_all(&mut *tx)
                .await?;
            (rows, false)
        } else if q.mode == Mode::Hybrid {
            let rows = hybrid::query_hybrid(
                &mut tx,
                &scope,
                q,
                &last,
                &snaps,
                &self.permit.denied_anchors,
            )
            .await?;
            (rows, true)
        } else {
            let trgm_thr = q.trigram_threshold.unwrap_or(0.25).clamp(0.05, 1.0);
            let trgm_guc = (trgm_thr - 1e-5).max(0.0);
            let (_, trgm_q): (String, String) = sqlx::query_as(
                "SELECT set_config('pg_trgm.word_similarity_threshold', $1::text, true), fs.trgm_key($2)",
            )
            .bind(format!("{trgm_guc:.6}"))
            .bind(&q.term)
            .fetch_one(&mut *tx)
            .await?;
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
            let min_v = q.min_value.clone().or_else(|| {
                if q.mode == Mode::Numeric {
                    numeric_term.clone()
                } else {
                    None
                }
            });
            let max_v = q.max_value.clone().or_else(|| {
                if q.mode == Mode::Numeric {
                    numeric_term.clone()
                } else {
                    None
                }
            });
            let match_sql = match q.mode {
                Mode::Literal => "position($2 in t.body) > 0",
                Mode::FullText => {
                    "to_tsvector('simple',t.mapping->>'normalized') @@ plainto_tsquery('simple',lower($2))"
                }
                Mode::Russian => {
                    "to_tsvector('fs.ru_unaccent'::regconfig, t.body) @@ websearch_to_tsquery('fs.ru_unaccent'::regconfig, $2)"
                }
                Mode::Trigram => {
                    "$16 OPERATOR(fs.<%) fs.trgm_key(t.body) AND fs.word_similarity($16, fs.trgm_key(t.body)) >= $9"
                }
                Mode::Numeric => {
                    "(EXISTS(SELECT FROM srch_observation_number n WHERE (n.gen,n.snap,n.ref,n.fragment)=(t.gen,t.snap,t.ref,t.fragment) AND ($10::text IS NULL OR n.value >= $10::numeric) AND ($11::text IS NULL OR n.value <= $11::numeric)) OR ($13::text IS NOT NULL AND $14::text IS NOT NULL AND $15::text IS NOT NULL AND EXISTS(SELECT FROM fs.srch_number_si_ext s WHERE (s.gen,s.snap,s.ref,s.fragment)=(t.gen,t.snap,t.ref,t.fragment) AND s.si_dimension=$13 AND s.si_range_low <= $15::numeric AND s.si_range_high >= $14::numeric)))"
                }
                Mode::Hybrid => unreachable!(),
            };
            let sql = format!(
                "WITH scope_snaps AS MATERIALIZED (
                    SELECT m.entry_gen AS gen, m.snap
                    FROM srch_index_member m
                    WHERE m.gen = $1 AND m.snap = ANY($3::text[])
                 ),
                 qctx AS (
                    SELECT websearch_to_tsquery('fs.ru_unaccent'::regconfig, $2) AS ru_q
                 ), scored AS MATERIALIZED (
                 SELECT t.gen,t.snap,t.ref,t.fragment,
                 (coalesce(ts_rank_cd(to_tsvector('fs.ru_unaccent'::regconfig, t.body), qctx.ru_q),0)::float8
                  + coalesce(fs.word_similarity($16, fs.trgm_key(t.body)),0)::float8 * 0.5
                  + CASE WHEN $12::text IS NOT NULL AND EXISTS(
                        SELECT FROM srch_observation_number n WHERE (n.gen,n.snap,n.ref,n.fragment)=(t.gen,t.snap,t.ref,t.fragment) AND n.value=$12::numeric
                    ) THEN 1.0 ELSE 0.0 END) AS rank
                 FROM srch_entry t
                 JOIN scope_snaps ss ON ss.gen=t.gen AND ss.snap=t.snap
                 JOIN lib_anchor a ON a.snap=t.snap AND a.ref=t.ref
                 CROSS JOIN qctx
                 WHERE ({match_sql})
                  AND readable(t.snap,t.ref)
                  AND (cardinality($8::text[])=0 OR NOT EXISTS(
                   SELECT FROM jsonb_array_elements(t.mapping->'ranges') v
                   WHERE v->'address'->>'ref'=ANY($8::text[]) OR EXISTS(
                    SELECT FROM unnest($8::text[]) denied WHERE starts_with(denied,(v->'address'->>'ref')||'-s'))))
                 ), page AS (
                    SELECT * FROM scored
                    WHERE $6::int<0 OR (-rank,snap,ref,fragment)>(
                        SELECT -rank,snap,ref,fragment FROM scored
                        WHERE (snap,ref,fragment)=($4::text,$5::text,$6))
                    ORDER BY rank DESC,snap,ref,fragment LIMIT $7
                 )
                 SELECT t.snap::text,t.ref::text,t.fragment,t.mapping,t.body,p.rank
                 FROM page p JOIN srch_entry t USING(gen,snap,ref,fragment)
                 ORDER BY p.rank DESC,t.snap,t.ref,t.fragment"
            );
            let rows = query(&sql)
                .bind(scope.generation)
                .bind(&q.term)
                .bind(&snaps)
                .bind(&last.0)
                .bind(&last.1)
                .bind(last.2)
                .bind(q.limit + 1)
                .bind(&self.permit.denied_anchors)
                .bind(trgm_thr)
                .bind(min_v)
                .bind(max_v)
                .bind(numeric_term)
                .bind(si_dim)
                .bind(si_low)
                .bind(si_high)
                .bind(&trgm_q)
                .fetch_all(&mut *tx)
                .await?;
            (rows, true)
        };
        let truncated = q.mode == Mode::Hybrid
            && rows
                .first()
                .map(|r| r.try_get::<bool, _>("truncated"))
                .transpose()?
                .unwrap_or(false);
        let more = rows.len() > q.limit as usize;
        let mut hits = Vec::new();
        for r in rows.iter().take(q.limit as usize) {
            last = (r.try_get(0)?, r.try_get(1)?, r.try_get(2)?);
            let mut item = scope.current[&last.0].clone();
            item["mapping"] = r.try_get(3)?;
            item["fragment"] = json!(r.try_get::<String, _>(4)?);
            item["source"] = json!(&self.permit.source);
            if use_rank {
                item["rank"] = json!(r.try_get::<f64, _>(5)?);
            }
            hits.push(item);
        }
        let chunk_hits = if q.include_chunks && self.permit.denied_anchors.is_empty() {
            let chunk_thr = q.trigram_threshold.unwrap_or(0.25).clamp(0.05, 1.0);
            let chunk_guc = (chunk_thr - 1e-5).max(0.0);
            let (_, chunk_trgm_q): (String, String) = sqlx::query_as(
                "SELECT set_config('pg_trgm.word_similarity_threshold', $1::text, true), fs.trgm_key($2)",
            )
            .bind(format!("{chunk_guc:.6}"))
            .bind(&q.term)
            .fetch_one(&mut *tx)
            .await?;
            let crows = query(
                "SELECT snap::text,part::text,chunk_no,anchor_from::text,anchor_to::text,body,source::text,
                 coalesce(ts_rank_cd(to_tsvector('fs.ru_unaccent'::regconfig, body), websearch_to_tsquery('fs.ru_unaccent'::regconfig, $2)),0)::float8 AS rank
                 FROM srch_part_chunk c
                 WHERE (c.gen,c.snap) IN (SELECT m.entry_gen,m.snap FROM srch_index_member m
                     WHERE m.gen=$1 AND m.snap=ANY($3::text[])) AND c.source=$7 AND readable(c.snap)
                   AND (to_tsvector('fs.ru_unaccent'::regconfig, body) @@ websearch_to_tsquery('fs.ru_unaccent'::regconfig, $2)
                        OR ($6 OPERATOR(fs.<%) fs.trgm_key(body) AND fs.word_similarity($6, fs.trgm_key(body)) >= $4))
                 ORDER BY rank DESC, snap, part, chunk_no LIMIT $5",
            )
            .bind(scope.generation)
            .bind(&q.term)
            .bind(&snaps)
            .bind(chunk_thr)
            .bind(q.limit)
            .bind(&chunk_trgm_q)
            .bind(&self.permit.source)
            .fetch_all(&mut *tx)
            .await?;
            crows
                .into_iter()
                .map(|r| {
                    Ok(json!({
                        "snap": r.try_get::<String, _>(0)?,
                        "part": r.try_get::<String, _>(1)?,
                        "chunk_no": r.try_get::<i32, _>(2)?,
                        "anchor_from": r.try_get::<String, _>(3)?,
                        "anchor_to": r.try_get::<String, _>(4)?,
                        "body": r.try_get::<String, _>(5)?,
                        "source": r.try_get::<String, _>(6)?,
                        "rank": r.try_get::<f64, _>(7)?,
                    }))
                })
                .collect::<Result<Vec<_>>>()?
        } else {
            Vec::new()
        };
        let token: Option<String> = if more {
            query("DELETE FROM srch_cursor WHERE expires<=clock_timestamp()")
                .execute(&mut *tx)
                .await?;
            Some(
                query_scalar(
                    "INSERT INTO srch_cursor(scope_sha,query_sha,snap,ref,fragment)
                VALUES($1,$2,$3,$4,$5) RETURNING token::text",
                )
                .bind(&scope.fingerprint)
                .bind(fp)
                .bind(last.0)
                .bind(last.1)
                .bind(last.2)
                .fetch_one(&mut *tx)
                .await?,
            )
        } else {
            None
        };
        let lag = scope.index_lag(&mut tx).await?;
        let mut answer = json!({"found":hits.len(),"hits":hits,"cursor":token,"generation":scope.generation,
            "unknown_remainder":scope.unknown || !scope.unindexed.is_empty() || truncated, "index_lag":lag,"redacted":false,"more":more});
        if q.include_chunks {
            answer["chunks"] = Value::Array(chunk_hits);
        }
        self.permit.check()?;
        tx.commit().await?;
        self.permit.check()?;
        Ok(answer)
    }
}

impl Scope {
    async fn index_lag(&self, db: &mut PgConnection) -> Result<Value> {
        if self.unindexed.is_empty() {
            let cut: Option<i64> = query_scalar("SELECT cut FROM srch_generation WHERE gen=$1")
                .bind(self.generation)
                .fetch_optional(db)
                .await?;
            return Ok(json!({"cut":cut,"heads":0,"oldest_ms":0}));
        }
        let (cut, heads, age): (Option<i64>, i64, Option<i64>) = sqlx::query_as(
            "WITH times AS (
                 SELECT m.snap,max(e.ts) AS promoted FROM unnest($2::text[]) m(snap)
                 JOIN lib_snapshot s ON s.snap=m.snap
                 LEFT JOIN wrk_event e ON e.rev=s.rev AND e.snap=m.snap AND e.kind='head.promoted' GROUP BY m.snap
             )
             SELECT (SELECT cut FROM srch_generation WHERE gen=$1),count(*),
                    CASE WHEN count(*)=0 THEN 0 WHEN count(promoted)=count(*) THEN
                    greatest(0,floor(extract(epoch FROM statement_timestamp()-min(promoted))*1000)::bigint) END
             FROM times")
            .bind(self.generation).bind(&self.unindexed).fetch_one(db).await?;
        Ok(json!({"cut":cut,"heads":heads,"oldest_ms":age}))
    }
}
