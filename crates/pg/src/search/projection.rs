//! PostgreSQL adapter around pure `unidock_core::projection::TextProjector`
//! and `unidock_core::blocks::SegmentAssembler`.
use super::*;
use unidock_core::{blocks::SegmentAssembler, projection::TextProjector};
use unidock_model::Error;

pub use unidock_core::projection::MAX_QUERY;

#[derive(Default)]
pub(super) struct Projection {
    core: TextProjector,
    pub bytes: usize,
    pub blocks: i32,
}

impl Projection {
    pub(super) fn end_part(&mut self) {
        self.blocks = 0;
        self.core.end_part();
    }

    pub(super) fn count(&self) -> i64 {
        self.core.count
    }

    pub(super) fn incomplete(&self) -> bool {
        self.core.incomplete
    }

    pub(super) fn set_incomplete(&mut self, flag: bool) {
        self.core.incomplete |= flag;
    }

    pub(super) fn first(&self) -> Option<&Value> {
        self.core.first.as_ref()
    }

    pub(super) fn matches(&self) -> u64 {
        self.core.matches
    }

    pub(super) async fn advance(
        &mut self,
        db: &mut PgConnection,
        scope: &Scope,
        p: &Permit,
        snap: &str,
        part: &str,
        task: Task<'_>,
    ) -> Result<bool> {
        let term = match task {
            Task::Scan(q) => Some(q),
            _ => None,
        };
        let (rev, blocks_count): (String, i32) = sqlx::query_as(
            "SELECT rev::text,blocks FROM lib_snapshot JOIN lib_part USING(snap)
             WHERE snap=$1 AND part=$2 AND acl='acl' AND lib_snapshot.state IN ('sealed','superseded') AND path_ok(rev) AND readable(snap)",
        )
        .bind(snap)
        .bind(part)
        .fetch_one(&mut *db)
        .await?;
        let start = self.blocks;
        let mut assembler = SegmentAssembler::default();
        while self.blocks < blocks_count {
            if matches!(task, Task::Index(_))
                && self.blocks - start >= 32
                && !assembler.in_progress()
            {
                return Ok(false);
            }
            p.check()?;
            let rows = query(
                "SELECT n,codec,body,bounds,
                 packed_sha=sha256(body)
                 AND (codec='zstd1' OR (raw_size=octet_length(body) AND raw_sha=packed_sha))
                 AND EXISTS(SELECT FROM wrk_event e WHERE (e.snap,e.part,e.n)=(b.snap,b.part,b.n)
                   AND e.kind='block.stored' AND e.proof=b.raw_sha),
                 (SELECT jsonb_object_agg(ref,locator) FROM lib_anchor a WHERE (a.snap,a.part,a.n)=(b.snap,b.part,b.n)),
                 raw_size,raw_sha::bytea,packed_sha::bytea
                 FROM lib_block b WHERE snap=$1 AND part=$2 AND n>=$3 ORDER BY n LIMIT 8",
            )
            .bind(snap)
            .bind(part)
            .bind(self.blocks)
            .fetch_all(&mut *db)
            .await?;
            ensure!(!rows.is_empty(), Error::Corrupt);
            for block in rows {
                ensure!(
                    block.try_get::<i32, _>(0)? == self.blocks && block.try_get::<bool, _>(4)?,
                    Error::Corrupt
                );
                self.blocks += 1;
                let codec: String = block.try_get(1)?;
                let packed: Vec<u8> = block.try_get(2)?;
                let bounds: Value = block.try_get(3)?;
                if !matches!(codec.as_str(), "json1" | "zstd1")
                    || bounds.get("page").is_some()
                    || bounds.get("entry").is_some()
                {
                    self.bytes += packed.len();
                    self.core.incomplete = true;
                    self.core.reset();
                    continue;
                }
                let body = blocks::decode_block(
                    &codec,
                    &packed,
                    block.try_get::<i32, _>(6)?,
                    block.try_get::<&[u8], _>(7)?,
                    block.try_get::<&[u8], _>(8)?,
                )?;
                self.bytes += body.len();
                let data: Value = serde_json::from_slice(&body)?;
                ensure!(
                    blocks::bounds(&data) == bounds
                        && blocks::refs(part, &data, &bounds)? == block.try_get::<Value, _>(5)?,
                    Error::Corrupt
                );
                for row in records(&data) {
                    let mut key = ref_key(part, row)?;
                    let root_hint = key
                        .rsplit_once("-s")
                        .and_then(|(r, s)| {
                            (!s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())).then_some(r)
                        })
                        .unwrap_or(&key);
                    let denied =
                        SegmentAssembler::is_anchor_denied(root_hint, &key, &p.denied_anchors);
                    let full;
                    let row = if !row["segment"].is_null() {
                        let Some((root, decoded, hidden)) =
                            assembler.push(part, &key, row, denied)?
                        else {
                            continue;
                        };
                        full = decoded;
                        key = root;
                        if hidden {
                            self.core.reset();
                            continue;
                        }
                        &full
                    } else {
                        ensure!(!assembler.in_progress(), Error::Corrupt);
                        if denied {
                            self.core.reset();
                            continue;
                        }
                        row
                    };
                    self.core.record(
                        row,
                        json!({"v": 1, "rev": rev, "space": scope.space, "snap": snap, "part": part, "ref": key}),
                        term,
                    )?;
                }
                if let Task::Index(generation) = task
                    && self.core.has_pending()
                {
                    let entries = self.core.take_entries();
                    query(
                        "INSERT INTO srch_entry SELECT $1,$2,anchor,fragment,body,mapping
                         FROM jsonb_to_recordset($3) AS x(anchor text,fragment int,body text,mapping jsonb)",
                    )
                    .bind(generation)
                    .bind(snap)
                    .bind(Value::Array(entries))
                    .execute(&mut *db)
                    .await?;
                    let tech_entries = self.core.take_tech_entries();
                    if !tech_entries.is_empty() {
                        query(
                            "INSERT INTO fs.srch_entry_tech_ext(gen,snap,ref,fragment,confusable_key,code_tokens)
                             SELECT $1,$2,x.anchor,x.fragment,x.confusable_key,
                                    coalesce((SELECT array_agg(v) FROM jsonb_array_elements_text(x.code_tokens) AS v), ARRAY[]::text[])
                             FROM jsonb_to_recordset($3) AS x(anchor text,fragment int,confusable_key text,code_tokens jsonb)",
                        )
                        .bind(generation)
                        .bind(snap)
                        .bind(Value::Array(tech_entries))
                        .execute(&mut *db)
                        .await?;
                    }
                    let nums = self.core.take_numbers();
                    if !nums.is_empty() {
                        query(
                            "INSERT INTO srch_observation_number(gen,snap,ref,fragment,ordinal,raw_lexeme,value,unit,dimension_group)
                             SELECT $1,$2,x.anchor,x.fragment,x.ordinal,x.raw_lexeme,x.value::numeric,x.unit,x.dimension_group
                             FROM jsonb_to_recordset($3) AS x(anchor text,fragment int,ordinal int,raw_lexeme text,value text,unit text,dimension_group int)",
                        )
                        .bind(generation)
                        .bind(snap)
                        .bind(Value::Array(nums))
                        .execute(&mut *db)
                        .await?;
                    }
                    let si_nums = self.core.take_si_numbers();
                    if !si_nums.is_empty() {
                        query(
                            "INSERT INTO fs.srch_number_si_ext(gen,snap,ref,fragment,ordinal,si_dimension,si_value,si_range_low,si_range_high,si_scale_factor,dim_tuple_si)
                             SELECT $1,$2,x.anchor,x.fragment,x.ordinal,x.si_dimension,
                                    x.si_value::numeric,x.si_range_low::numeric,x.si_range_high::numeric,x.si_scale_factor::numeric,
                                    CASE WHEN x.dim_tuple_si IS NULL OR jsonb_typeof(x.dim_tuple_si) <> 'array' THEN NULL
                                         ELSE (SELECT array_agg(v::numeric) FROM jsonb_array_elements_text(x.dim_tuple_si) AS v) END
                             FROM jsonb_to_recordset($3) AS x(anchor text,fragment int,ordinal int,si_dimension text,si_value text,si_range_low text,si_range_high text,si_scale_factor text,dim_tuple_si jsonb)",
                        )
                        .bind(generation)
                        .bind(snap)
                        .bind(Value::Array(si_nums))
                        .execute(&mut *db)
                        .await?;
                    }
                    let chunks = self.core.take_chunks();
                    if !chunks.is_empty() {
                        query(
                            "INSERT INTO srch_part_chunk(gen,snap,part,chunk_no,anchor_from,anchor_to,body,source)
                             SELECT $1,$2,$3,x.chunk_no,x.anchor_from,x.anchor_to,x.body,$4
                             FROM jsonb_to_recordset($5) AS x(chunk_no int,anchor_from text,anchor_to text,body text)",
                        )
                        .bind(generation)
                        .bind(snap)
                        .bind(part)
                        .bind(&p.source)
                        .bind(Value::Array(chunks))
                        .execute(&mut *db)
                        .await?;
                    }
                }
            }
        }
        ensure!(
            !assembler.in_progress() && self.blocks == blocks_count,
            Error::Corrupt
        );
        Ok(true)
    }
}

pub(super) enum Task<'a> {
    Index(i64),
    Scan(&'a str),
}
