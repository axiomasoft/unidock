use super::*;
use fasynthes_model::Error;

// Byte offsets refer to original UTF-8. A cell is a stream of its own.
// Text records retain their line endings. We only concatenate inside
// one part, never over a denial, an opaque record or a change of layer.
const WIDTH: usize = 4096;
pub const MAX_QUERY: usize = 256;

#[derive(Default)]
pub(super) struct Projection {
    tail: String,
    ranges: Vec<Value>,
    entries: Vec<Value>,
    pub count: i64,
    pub incomplete: bool,
    pub first: Option<Value>,
    pub matches: u64,
    pub bytes: usize,
    pub blocks: i32,
}
impl Projection {
    pub(super) fn end_part(&mut self) {
        self.blocks = 0;
        self.reset();
    }
    fn reset(&mut self) {
        self.tail.clear();
        self.ranges.clear();
    }
    fn emit(&mut self, text: &str, address: &Value, term: Option<&str>, join: bool) -> Result<()> {
        if !join {
            self.reset();
        }
        let mut start = 0;
        while start < text.len() {
            let end = text.floor_char_boundary((start + WIDTH).min(text.len()));
            let prefix = self.tail.len();
            self.tail.push_str(&text[start..end]);
            let len = self.tail.len();
            self.ranges
                .push(json!({"address":address,"offset":start,"from":prefix,"to":len}));
            if let Some(q) = term {
                // Count overlapping occurrences once, owned by their final byte.
                let mut at = (prefix + 1).saturating_sub(q.len());
                at = self.tail.ceil_char_boundary(at);
                while let Some(pos) = self.tail[at..].find(q) {
                    let i = at + pos;
                    self.matches += 1;
                    self.first
                        .get_or_insert_with(|| json!({"ranges":self.ranges,"match":[i,i+q.len()]}));
                    at = self.tail.ceil_char_boundary(i + 1);
                }
            } else {
                // PostgreSQL cannot represent NUL. Keep the stream available
                // for strict scan and declare the gap instead of rewriting it.
                if self.tail.contains('\0') {
                    self.incomplete = true;
                } else {
                    let long = self.tail.split_whitespace().any(|w| w.len() > 2046);
                    self.incomplete |= long;
                    self.entries.push(json!({"anchor":address["ref"],"fragment":self.count,
                        "body":self.tail,"mapping":{"prefix":prefix,"ranges":self.ranges,"long":long,
                        "normalized":self.tail.to_lowercase(),"before":self.tail[..prefix].to_lowercase(),
                        "after":self.tail[prefix..].to_lowercase(),"layer":if join{"text"}else{"cell"}}}));
                    self.count += 1;
                }
            }
            let drop = self
                .tail
                .floor_char_boundary(len.saturating_sub(term.map_or(MAX_QUERY, str::len) - 1));
            self.tail.drain(..drop);
            self.ranges.retain_mut(|r| {
                let from = r["from"].as_u64().unwrap() as usize;
                let to = r["to"].as_u64().unwrap() as usize;
                if to <= drop {
                    return false;
                }
                r["offset"] =
                    json!(r["offset"].as_u64().unwrap() as usize + drop.saturating_sub(from));
                r["from"] = json!(from.saturating_sub(drop));
                r["to"] = json!(to - drop);
                true
            });
            start = end;
        }
        if !join {
            self.reset();
        }
        Ok(())
    }

    fn record(&mut self, row: &Value, mut a: Value, term: Option<&str>) -> Result<()> {
        if let Some(text) = row["text"].as_str() {
            a["selector"] = json!({"kind":"record","path":[row["row"].to_string()]});
            return self.emit(text, &a, term, true);
        }
        self.reset();
        let Some(cells) = row["cells"].as_object() else {
            self.incomplete = true;
            return Ok(());
        };
        for (key, cell) in cells {
            if !cell["merge_origin"].is_null() && cell["merge_origin"] != *key {
                continue;
            }
            // A shared formula requires another anchor. Never publish its
            // dependent cache as an independently readable cell.
            if !cell["master_cell"].is_null() {
                self.incomplete = true;
                continue;
            }
            let value = if cell["type"] == "s" {
                &row["strings"][key]
            } else {
                &cell["cache"]["lexeme"]
            };
            if let Some(text) = value.as_str() {
                ensure!(
                    coordinate(key)?.1 as u64 == row["row"].as_u64().context("row")?,
                    Error::Corrupt
                );
                a["selector"] = json!({"cell":key});
                self.emit(text, &a, term, false)?;
            }
        }
        Ok(())
    }
}

pub(super) enum Task<'a> {
    Index(i64),
    Scan(&'a str),
}

impl Projection {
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
        let (rev,blocks):(String,i32)=sqlx::query_as("SELECT rev::text,blocks FROM snapshot JOIN part USING(snap)
        WHERE snap=$1 AND part=$2 AND acl='acl' AND snapshot.state='sealed' AND path_ok(rev) AND readable(snap)")
        .bind(snap).bind(part).fetch_one(&mut *db).await?;
        let out = self;
        let start = out.blocks;
        let mut segmented = String::new();
        let mut segment = 0;
        let mut hidden = false;
        let mut record_sha = Value::Null;
        let mut root = String::new();
        while out.blocks < blocks {
            if matches!(task, Task::Index(_)) && out.blocks - start >= 128 && segment == 0 {
                return Ok(false);
            }
            p.check()?;
            let rows=query("SELECT n,codec,body,bounds,
            raw_size=octet_length(body) AND raw_sha=packed_sha AND raw_sha=sha256(body)
            AND EXISTS(SELECT FROM event e WHERE (e.snap,e.part,e.n)=(b.snap,b.part,b.n)
              AND e.kind='block.stored' AND e.proof=b.raw_sha),
            (SELECT jsonb_object_agg(ref,locator) FROM anchor a WHERE (a.snap,a.part,a.n)=(b.snap,b.part,b.n))
            FROM block b WHERE snap=$1 AND part=$2 AND n>=$3 ORDER BY n LIMIT 8")
            .bind(snap).bind(part).bind(out.blocks).fetch_all(&mut *db).await?;
            ensure!(!rows.is_empty(), Error::Corrupt);
            for block in rows {
                ensure!(
                    block.try_get::<i32, _>(0)? == out.blocks && block.try_get::<bool, _>(4)?,
                    Error::Corrupt
                );
                out.blocks += 1;
                let body: Vec<u8> = block.try_get(2)?;
                out.bytes += body.len();
                let bounds: Value = block.try_get(3)?;
                if block.try_get::<String, _>(1)? != "json1"
                    || bounds.get("page").is_some()
                    || bounds.get("entry").is_some()
                {
                    out.incomplete = true;
                    out.reset();
                    continue;
                }
                let data: Value = serde_json::from_slice(&body)?;
                ensure!(
                    blocks::bounds(&data) == bounds
                        && blocks::refs(part, &data, &bounds)? == block.try_get::<Value, _>(5)?,
                    Error::Corrupt
                );
                for row in records(&data) {
                    let mut key = ref_key(part, row)?;
                    let denied = p.denied_anchors.contains(&key);
                    let full;
                    let row = if !row["segment"].is_null() {
                        if segment == 0 {
                            root = key.clone();
                            record_sha = row["record"].clone();
                            hidden = false;
                        }
                        hidden |= denied;
                        ensure!(
                            segment < 64
                                && row["segment"] == segment
                                && row["record"] == record_sha
                                && row["range"][0] == segmented.len(),
                            Error::Corrupt
                        );
                        segmented.push_str(row["fragment"].as_str().context(Error::Corrupt)?);
                        segment += 1;
                        ensure!(
                            row["range"][1] == segmented.len() && segmented.len() <= 24 << 20,
                            Error::Corrupt
                        );
                        if row["last"] != true {
                            continue;
                        }
                        ensure!(hash(&segmented) == record_sha, Error::Corrupt);
                        full = serde_json::from_str(&segmented)?;
                        segmented.clear();
                        segment = 0;
                        key = root.clone();
                        ensure!(ref_key(part, &full)? == key, Error::Corrupt);
                        if hidden {
                            out.reset();
                            continue;
                        }
                        &full
                    } else {
                        ensure!(segment == 0, Error::Corrupt);
                        if denied {
                            out.reset();
                            continue;
                        }
                        row
                    };
                    out.record(
                    row,
                    json!({"v":1,"rev":rev,"space":scope.space,"snap":snap,"part":part,"ref":key}),
                    term,
                )?;
                }
                if let Task::Index(generation) = task
                    && !out.entries.is_empty()
                {
                    query("INSERT INTO search_entry SELECT $1,$2,anchor,fragment,body,mapping
                    FROM jsonb_to_recordset($3) AS x(anchor text,fragment int,body text,mapping jsonb)")
                    .bind(generation).bind(snap).bind(Value::Array(std::mem::take(&mut out.entries))).execute(&mut *db).await?;
                }
            }
        }
        ensure!(segment == 0 && out.blocks == blocks, Error::Corrupt);
        Ok(true)
    }
}
