use super::*;
use projection::{MAX_QUERY, Task};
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

// No caller-supplied generation number or checksum is accepted for publication.
pub struct Staged {
    generation: i64,
    scope: Vec<u8>,
    proof: Vec<u8>,
}

// A partial build is never selected. Release the authority lock and PG
// guard between batches, then compare the cut before reusing the text tail.
pub async fn stage(db: &mut PgConnection, policy: &dyn PolicyGate) -> Result<Staged> {
    let (scope, generation) = {
        let permit = policy.library()?;
        ensure!(permit.denied_anchors.is_empty(), Error::Denied);
        let library = Library {
            permit: &permit,
            policy,
        };
        let approved = library.authorize_search(db).await?;
        let mut tx = db.begin().await?;
        let scope = library.scope(&mut tx, &approved, None).await?;
        let generation: i64 = query_scalar(
            "INSERT INTO srch_generation(recipe,cut,state) VALUES($1,$2,'building') RETURNING gen",
        )
        .bind(sha("simple/1:literal-256:utf8:cell-or-text"))
        .bind(scope.cut)
        .fetch_one(&mut *tx)
        .await?;
        // Carry only references for other bindings, never their payloads.
        query(
            "INSERT INTO srch_index_member SELECT $1,m.snap,m.entries,m.incomplete,m.proof,m.entry_gen
            FROM srch_index_member m JOIN lib_head h USING(snap) JOIN host_refs x USING(rev)
            WHERE m.gen=$2 AND x.source<>$3 AND path_ok(x.rev) AND readable(h.snap)",
        )
        .bind(generation)
        .bind(scope.generation)
        .bind(&permit.source)
        .execute(&mut *tx)
        .await?;
        permit.check()?;
        tx.commit().await?;
        (scope, generation)
    };
    let mut proofs = Vec::new();
    for snap in &scope.heads {
        let mut index = 0i64;
        let mut out = projection::Projection::default();
        loop {
            let permit = policy.library()?;
            let expected: String = query_scalar("SELECT rev::text FROM lib_snapshot WHERE snap=$1")
                .bind(snap)
                .fetch_one(&mut *db)
                .await?;
            let (source, c, _) = binding(db, &expected).await?;
            let p = policy.require(&c, "search")?;
            ensure!(
                p.source == source
                    && p.source == permit.source
                    && p.epoch == permit.epoch
                    && p.watermark == permit.watermark
                    && p.denied_anchors.is_empty()
                    && permit.denied_anchors.is_empty(),
                Error::Denied
            );
            let mut tx = db.begin().await?;
            query("SELECT guard($1)")
                .bind(permit.epoch)
                .execute(&mut *tx)
                .await?;
            let (rev,manifest,partial):(String,String,bool)=sqlx::query_as(
                "SELECT s.rev::text,encode(s.manifest,'hex'),s.inventory<>'complete' FROM lib_snapshot s
                 JOIN lib_head USING(snap,rev) CROSS JOIN lib_gate g WHERE s.snap=$1 AND g.catalog_epoch=$2
                 AND g.active_index IS NOT DISTINCT FROM $3 AND g.watermark=$4 AND g.space::text=$5
                 AND readable(s.snap) AND path_ok(s.rev)")
                .bind(snap).bind(scope.cut).bind(scope.generation).bind(&permit.watermark).bind(&scope.space)
                .fetch_optional(&mut *tx).await?.context(Error::Stale)?;
            ensure!(rev == expected, Error::Stale);
            p.check()?;
            let parts:Vec<(String,String)>=sqlx::query_as(
                "SELECT part::text,state FROM lib_part WHERE snap=$1 AND ordinal>=$2 ORDER BY ordinal LIMIT 128")
                .bind(snap).bind(index).fetch_all(&mut *tx).await?;
            let mut finished = parts.len() < 128;
            // Keep each staged batch well inside the 4s policy Permit lease and 5s statement timeout.
            let mut budget = 32;
            for (part, state) in parts {
                if budget <= 0 {
                    finished = false;
                    break;
                }
                let before = out.blocks;
                if !out
                    .advance(&mut tx, &scope, &p, snap, &part, Task::Index(generation))
                    .await?
                {
                    finished = false;
                    break;
                }
                budget -= (out.blocks - before).max(1);
                out.end_part();
                out.set_incomplete(state == "gap");
                index += 1;
            }
            if finished {
                let incomplete = out.incomplete() || partial;
                let proof = digest(&json!([
                    snap,
                    manifest,
                    out.count(),
                    incomplete,
                    generation
                ]));
                query("INSERT INTO srch_index_member VALUES($1,$2,$3,$4,$5,$1)")
                    .bind(generation)
                    .bind(snap)
                    .bind(out.count())
                    .bind(incomplete)
                    .bind(&proof)
                    .execute(&mut *tx)
                    .await?;
                proofs.push(proof);
            }
            p.check()?;
            permit.check()?;
            tx.commit().await?;
            if finished {
                break;
            }
        }
    }
    Ok(Staged {
        generation,
        scope: scope.fingerprint,
        proof: digest(&json!([generation, scope.generation, scope.cut, proofs])),
    })
}

impl Library<'_> {
    pub async fn publish(&self, db: &mut PgConnection, staged: Staged) -> Result<i64> {
        let approved = self.authorize_search(db).await?;
        let mut tx = db.begin().await?;
        crate::gate::lock_global_exclusive(&mut tx).await?;
        query("SELECT epoch FROM lib_gate")
            .execute(&mut *tx)
            .await?;
        let scope = self.scope(&mut tx, &approved, None).await?;
        ensure!(scope.fingerprint == staged.scope, Error::Stale);
        query("SELECT gen FROM srch_generation WHERE gen=$1 AND state='building' FOR UPDATE")
            .bind(staged.generation)
            .fetch_one(&mut *tx)
            .await?;
        let valid:bool=query_scalar("WITH expected AS (SELECT snap,entries FROM srch_index_member WHERE gen=$1 AND entry_gen=gen),
            actual AS (SELECT snap,count(*) AS n FROM srch_entry WHERE gen=$1 GROUP BY snap)
            SELECT (SELECT count(*) FROM expected)=$2 AND NOT EXISTS(
             SELECT FROM expected FULL JOIN actual USING(snap) WHERE entries IS DISTINCT FROM coalesce(n,0))")
            .bind(staged.generation).bind(scope.heads.len() as i64).fetch_one(&mut *tx).await?;
        ensure!(valid, Error::Corrupt);
        query("SELECT switch_index($1,$2,$3)")
            .bind(self.permit.epoch)
            .bind(staged.generation)
            .bind(staged.proof)
            .execute(&mut *tx)
            .await?;
        self.permit.check()?;
        tx.commit().await?;
        Ok(staged.generation)
    }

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
        let approved = self.authorize_search(db).await?;
        let mut tx = db.begin().await?;
        let scope = self.scope(&mut tx, &approved, q.tag.as_ref()).await?;
        let fp = digest(&json!(["lookup/1", q]));
        let mut last = (String::new(), String::new(), -1i32);
        if let Some(token) = cursor {
            last=sqlx::query_as("SELECT snap::text,ref::text,fragment FROM srch_cursor
                WHERE token=$1::text::uuid AND scope_sha=$2 AND query_sha=$3 AND expires>clock_timestamp()")
                .bind(token).bind(&scope.fingerprint).bind(&fp).fetch_optional(&mut *tx).await?.context(Error::Stale)?;
        }
        let snaps: Vec<_> = scope.current.keys().collect();
        let (rows, use_rank) = if matches!(q.mode, Mode::Literal | Mode::FullText) && !q.ranked {
            let sql = match q.mode {
                Mode::Literal => {
                    "position(convert_to($2,'UTF8') in substring(convert_to(body,'UTF8') FROM greatest(1,(mapping->>'prefix')::int-octet_length($2::text)+2)))>0"
                }
                Mode::FullText => {
                    "to_tsvector('simple',mapping->>'normalized') @@ phraseto_tsquery('simple',$2) AND
                 (NOT (to_tsvector('simple',mapping->>'before') @@ phraseto_tsquery('simple',$2))
                 OR to_tsvector('simple',mapping->>'after') @@ phraseto_tsquery('simple',$2))"
                }
                _ => unreachable!(),
            };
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
                 )
                 SELECT t.snap::text,t.ref::text,t.fragment,t.mapping,t.body,
                 (coalesce(ts_rank_cd(to_tsvector('fs.ru_unaccent'::regconfig, t.body), qctx.ru_q),0)::float8
                  + coalesce(fs.word_similarity($16, fs.trgm_key(t.body)),0)::float8 * 0.5
                  + CASE WHEN $12::text IS NOT NULL AND EXISTS(
                        SELECT FROM srch_observation_number n WHERE (n.gen,n.snap,n.ref,n.fragment)=(t.gen,t.snap,t.ref,t.fragment) AND n.value=$12::numeric
                    ) THEN 1.0 ELSE 0.0 END) AS rank
                 FROM srch_entry t
                 JOIN scope_snaps ss ON ss.gen=t.gen AND ss.snap=t.snap
                 JOIN lib_anchor a ON a.snap=t.snap AND a.ref=t.ref
                 CROSS JOIN qctx
                 WHERE (t.snap,t.ref,t.fragment)>($4::text COLLATE \"C\",$5::text COLLATE \"C\",$6)
                  AND ({match_sql})
                  AND readable(t.snap,t.ref)
                  AND (cardinality($8::text[])=0 OR NOT EXISTS(
                   SELECT FROM jsonb_array_elements(t.mapping->'ranges') v
                   WHERE v->'address'->>'ref'=ANY($8::text[]) OR EXISTS(
                    SELECT FROM unnest($8::text[]) denied WHERE starts_with(denied,(v->'address'->>'ref')||'-s'))))
                 ORDER BY rank DESC, t.snap, t.ref, t.fragment LIMIT $7"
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
        let chunk_hits = if q.include_chunks {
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
                 FROM srch_part_chunk
                 WHERE gen=$1 AND snap=ANY($3::text[])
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
        let mut answer = json!({"found":hits.len(),"hits":hits,"cursor":token,"generation":scope.generation,
            "unknown_remainder":scope.unknown,"redacted":false,"more":more});
        if q.include_chunks {
            answer["chunks"] = Value::Array(chunk_hits);
        }
        self.permit.check()?;
        tx.commit().await?;
        self.permit.check()?;
        Ok(answer)
    }
}
