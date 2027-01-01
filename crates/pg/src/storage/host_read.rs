//! Receipt-scoped reads. The policy lease spans the reply. No cursor table,
//! original file, worker or analysis queue participates in a read.
use crate::*;
use anyhow::Context;
use unidock_core::Permit;
use unidock_model::Error;

pub(crate) async fn read(
    db: &mut PgConnection,
    p: &Permit,
    c: &HostCommand,
    req: &HostRead,
    content_summary: bool,
) -> Result<Value> {
    let r = &req.receipt;
    ensure!(
        p.denied_anchors.is_empty() && r.request_sha == hex::encode(c.fingerprint_for(&p.source)),
        Error::Denied
    );
    let mut tx = db.begin().await?;
    query("SELECT guard($1)")
        .bind(p.epoch)
        .execute(&mut *tx)
        .await?;
    ensure!(
        resolve(&mut tx, c, &r.rev, p).await? == r.doc,
        Error::Denied
    );
    let pinned = match &req.query {
        ReadQuery::Page { after, .. } => after.as_ref().map(|pos| pos.snap.as_str()),
        ReadQuery::Address(a) => Some(a.snap.as_str()),
    };
    // Only the first request selects a head. Never substitute a different
    // snapshot for a pinned, disputed or unavailable one.
    let row = query(
        "SELECT g.space::text,s.snap::text,s.state,s.reason::text,
        jsonb_build_object('reader',encode(s.reader,'hex'),'inventory',s.inventory,
        'reason',s.reason,'expected',s.expected),readable(s.snap)
        AND NOT EXISTS(SELECT FROM lib_part WHERE snap=s.snap AND acl<>'acl')
        FROM lib_gate g CROSS JOIN lib_snapshot s LEFT JOIN lib_head h ON h.rev=s.rev
        WHERE s.rev=$1 AND (CASE WHEN $2::text IS NULL THEN h.snap IS NULL OR h.snap=s.snap ELSE s.snap=$2 END)
        ORDER BY s.snap DESC LIMIT 1",
    )
    .bind(&r.rev)
    .bind(pinned)
    .fetch_optional(&mut *tx)
    .await?;
    let Some(row) = row else {
        ensure!(pinned.is_none(), Error::Denied);
        return Ok(json!({"state":"pending"}));
    };
    let space: String = row.try_get(0)?;
    let snap: String = row.try_get(1)?;
    let state: String = row.try_get(2)?;
    ensure!(
        row.try_get::<bool, _>(5)?
            && (pinned.is_none() || matches!(state.as_str(), "sealed" | "superseded")),
        Error::Denied
    );
    match state.as_str() {
        "building" => return Ok(json!({"state":"pending"})),
        "failed" => return Ok(json!({"state":"failed","reason":row.try_get::<String,_>(3)?})),
        "sealed" | "superseded" => (),
        _ => anyhow::bail!(Error::Corrupt),
    }
    let mut data: Value = row.try_get(4)?;
    data["snap"] = json!(snap);
    data["space"] = json!(space);
    data["rev"] = json!(r.rev);
    if content_summary {
        data["content_summary"] = summarize(&mut tx, &snap, &data).await?;
    }
    let view = View {
        receipt: r,
        space: &space,
        snap: &snap,
    };
    match &req.query {
        ReadQuery::Page { limit, after } => {
            view.page(&mut tx, &mut data, *limit, after.as_ref())
                .await?;
        }
        ReadQuery::Address(a) => {
            ensure!(a.space == space && a.rev == r.rev, Error::Denied);
            let n: i32 =
                query_scalar("SELECT n FROM lib_anchor WHERE snap=$1 AND part=$2 AND ref=$3")
                    .bind(&snap)
                    .bind(&a.part)
                    .bind(&a.anchor)
                    .fetch_optional(&mut *tx)
                    .await?
                    .context(Error::Denied)?;
            let address = json!(a);
            data["state"] = json!("item");
            data["item"] = if let ReadSelector::Cell(selector) = &a.selector {
                let key = Address {
                    v: 1,
                    space,
                    rev: a.rev.clone(),
                    snap,
                    part: a.part.clone(),
                    anchor: a.anchor.clone(),
                    selector: selector.clone(),
                };
                let cell = blocks::read(&mut tx, p, c, &key)
                    .await
                    .map_err(|_| anyhow::anyhow!(Error::Denied))?;
                json!({"address":address,"value":cell})
            } else {
                view.block(&mut tx, &a.part, n)
                    .await?
                    .into_iter()
                    .find(|item| item["address"] == address)
                    .context(Error::Denied)?
            };
        }
    }
    p.check()?;
    tx.commit().await?;
    Ok(data)
}

/// A verified empty part is fully read. A gap can retain a readable block prefix.
async fn summarize(db: &mut PgConnection, snap: &str, data: &Value) -> Result<Value> {
    let (readable, gaps, prefix, pending): (i64, i64, i64, i64) = sqlx::query_as(
        "SELECT count(*) FILTER (WHERE state IN ('stored','empty')),
             count(*) FILTER (WHERE state='gap'),
             count(*) FILTER (WHERE state='gap' AND blocks>0),
             count(*) FILTER (WHERE state='pending')
         FROM lib_part WHERE snap=$1",
    )
    .bind(snap)
    .fetch_one(db)
    .await?;
    ensure!(pending == 0 && readable + gaps > 0, Error::Corrupt);
    let status = if data["inventory"] == "partial" {
        "partial"
    } else {
        ensure!(
            data["expected"].as_i64() == Some(readable + gaps),
            Error::Corrupt
        );
        match (readable, gaps, prefix) {
            (_, 0, _) => "complete",
            (0, _, 0) => "unreadable",
            _ => "partial",
        }
    };
    Ok(
        json!({"state":status,"readable_parts":readable,"gap_parts":gaps,"partial_gap_parts":prefix}),
    )
}

struct View<'a> {
    receipt: &'a ReadReceipt,
    space: &'a str,
    snap: &'a str,
}
impl View<'_> {
    // A continuation checksum detects accidental mixing. It confers no rights.
    fn checksum(&self, ordinal: i64, block: i32, index: usize) -> String {
        hex::encode(digest(&json!([
            "host-read/1",
            self.space,
            self.receipt.request_sha,
            self.snap,
            ordinal,
            block,
            index
        ])))
    }
    fn cursor(&self, ordinal: i64, block: i32, index: usize) -> Cursor {
        Cursor {
            snap: self.snap.into(),
            ordinal,
            block,
            index,
            checksum: self.checksum(ordinal, block, index),
        }
    }
    async fn page(
        &self,
        db: &mut PgConnection,
        data: &mut Value,
        limit: usize,
        after: Option<&Cursor>,
    ) -> Result<()> {
        let (ordinal, n, index) = if let Some(pos) = after {
            ensure!(
                pos.checksum == self.checksum(pos.ordinal, pos.block, pos.index),
                Error::Denied
            );
            (pos.ordinal, pos.block, pos.index)
        } else {
            (0, 0, 0)
        };
        let part: Value = query_scalar(
            "SELECT jsonb_build_object('id',part,'ordinal',ordinal,
                'state',state,'reason',reason,'blocks',blocks,'name',locator->>'name',
                'visibility',locator->>'visibility','format',locator->>'format',
                'date1904',locator->'date1904') FROM lib_part WHERE snap=$1 AND ordinal=$2",
        )
        .bind(self.snap)
        .bind(ordinal)
        .fetch_optional(&mut *db)
        .await?
        .context(Error::Denied)?;
        let blocks = part["blocks"].as_i64().context(Error::Corrupt)?;
        let mut items = if blocks == 0 {
            ensure!(n == 0 && index == 0, Error::Denied);
            vec![]
        } else {
            ensure!(i64::from(n) < blocks, Error::Denied);
            let items = self
                .block(db, part["id"].as_str().context(Error::Corrupt)?, n)
                .await?;
            ensure!(index < items.len(), Error::Denied);
            items
        };
        let next = if index + limit < items.len() {
            Some(self.cursor(ordinal, n, index + limit))
        } else if i64::from(n) + 1 < blocks {
            Some(self.cursor(ordinal, n + 1, 0))
        } else if query_scalar::<_, bool>(
            "SELECT EXISTS(SELECT FROM lib_part WHERE snap=$1 AND ordinal=$2)",
        )
        .bind(self.snap)
        .bind(ordinal + 1)
        .fetch_one(&mut *db)
        .await?
        {
            Some(self.cursor(ordinal + 1, 0, 0))
        } else {
            None
        };
        items.truncate(index + limit);
        data["state"] = json!("page");
        data["part"] = part;
        data["items"] = Value::Array(items.split_off(index));
        data["next"] = json!(next);
        Ok(())
    }

    async fn block(&self, db: &mut PgConnection, part: &str, n: i32) -> Result<Vec<Value>> {
        let b = query(
            "SELECT codec,body,raw_size,raw_sha::bytea,packed_sha::bytea,bounds,
            codec IN ('json1','zstd1') AND packed_sha=sha256(body)
            AND (codec='zstd1' OR (raw_sha=packed_sha AND raw_size=octet_length(body)))
            AND EXISTS(SELECT FROM wrk_event e WHERE (e.snap,e.part,e.n)=(b.snap,b.part,b.n)
              AND e.kind='block.stored' AND e.proof=b.raw_sha),
            (SELECT jsonb_object_agg(ref,locator) FROM lib_anchor a WHERE (a.snap,a.part,a.n)=(b.snap,b.part,b.n))
            FROM lib_block b WHERE snap=$1 AND part=$2 AND n=$3",
        )
        .bind(self.snap)
        .bind(part)
        .bind(n)
        .fetch_optional(db)
        .await?
        .context(Error::Corrupt)?;
        ensure!(b.try_get::<bool, _>(6)?, Error::Corrupt);
        let raw = blocks::decode_block(
            b.try_get::<&str, _>(0)?,
            b.try_get::<&[u8], _>(1)?,
            b.try_get::<i32, _>(2)?,
            b.try_get::<&[u8], _>(3)?,
            b.try_get::<&[u8], _>(4)?,
        )?;
        let body: Value = serde_json::from_slice(&raw)?;
        let bounds: Value = b.try_get(5)?;
        ensure!(
            blocks::bounds(&body) == bounds
                && blocks::refs(part, &body, &bounds)? == b.try_get::<Value, _>(7)?,
            Error::Corrupt
        );
        records(&body)
            .iter()
            .map(|row| self.item(part, row))
            .collect()
    }

    fn item(&self, part: &str, row: &Value) -> Result<Value> {
        let path = row["row"].to_string();
        let selector = if let Some(i) = row["segment"].as_u64() {
            json!({"kind":"segment","path":[path,i.to_string()]})
        } else {
            json!({"kind":"record","path":[path]})
        };
        let address = Address {
            v: 1,
            space: self.space.to_owned(),
            rev: self.receipt.rev.clone(),
            snap: self.snap.to_owned(),
            part: part.to_owned(),
            anchor: ref_key(part, row)?,
            selector,
        };
        Ok(json!({"address":address,"value":row}))
    }
}
