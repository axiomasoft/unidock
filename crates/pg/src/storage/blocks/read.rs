//! Authenticated block read, segmented row reassembly, cell lookup, and block-grouped search.

use super::decode_block;
use crate::*;
use anyhow::Context;
use std::collections::{HashMap, HashSet};
use unidock_core::Permit;
use unidock_model::Error;

async fn packet(db: &mut PgConnection, p: &Permit, c: &HostCommand, a: &Address) -> Result<Value> {
    ensure!(a.v == 1, Error::BadSchema);
    ensure!(!p.denied_anchors.contains(&a.anchor), Error::Denied);
    resolve(db, c, &a.rev, p).await?;
    let r=query("SELECT b.codec,b.body,b.raw_size,b.raw_sha::bytea,b.packed_sha::bytea FROM lib_snapshot s JOIN lib_anchor a USING(snap) JOIN lib_block b USING(snap,part,n)
 JOIN lib_gate g ON g.ready AND g.epoch=$1 AND g.space::text=$2
 WHERE s.rev=$3 AND s.snap=$4 AND a.part=$5 AND a.ref=$6 AND s.state IN ('sealed','superseded') AND path_ok(s.rev) AND readable(s.snap,a.ref)
 AND b.codec IN ('json1','zstd1') AND b.packed_sha=sha256(b.body)
 AND (b.codec='zstd1' OR (b.raw_sha=b.packed_sha AND b.raw_size=octet_length(b.body))) AND a.locator=b.bounds")
 .bind(p.epoch).bind(&a.space).bind(&a.rev).bind(&a.snap).bind(&a.part).bind(&a.anchor).fetch_one(db).await?;
    p.check()?;
    let data = decode_block(
        r.try_get::<&str, _>(0)?,
        r.try_get::<&[u8], _>(1)?,
        r.try_get::<i32, _>(2)?,
        r.try_get::<&[u8], _>(3)?,
        r.try_get::<&[u8], _>(4)?,
    )?;
    let body: Value = serde_json::from_slice(&data)?;
    let row = records(&body)
        .iter()
        .find(|r| ref_key(&a.part, r).is_ok_and(|key| key == a.anchor))
        .context(Error::Corrupt)?;
    Ok(row.clone())
}

pub async fn row(db: &mut PgConnection, p: &Permit, c: &HostCommand, a: &Address) -> Result<Value> {
    let mut data = packet(db, p, c, a).await?;
    if data["segment"].is_null() {
        return Ok(data);
    }
    let mut key = a.clone();
    let mut raw = String::new();
    let record = data["record"].clone();
    for i in 0..64 {
        ensure!(
            data["segment"] == i && data["record"] == record && data["range"][0] == raw.len(),
            Error::Corrupt
        );
        raw.push_str(data["fragment"].as_str().context(Error::Corrupt)?);
        ensure!(
            data["range"][1] == raw.len() && raw.len() <= 24 << 20,
            Error::Corrupt
        );
        if data["last"] == true {
            ensure!(hash(&raw) == record, Error::Corrupt);
            let row = serde_json::from_str(&raw)?;
            ensure!(ref_key(&a.part, &row)? == a.anchor, Error::Corrupt);
            p.check()?;
            return Ok(row);
        }
        key.anchor = format!("{}-s{}", a.anchor, i + 1);
        data = packet(db, p, c, &key).await?;
    }
    anyhow::bail!(Error::Limit)
}

pub async fn read(
    db: &mut PgConnection,
    p: &Permit,
    c: &HostCommand,
    a: &Address,
) -> Result<Value> {
    let (_, r) = coordinate(&a.selector.cell)?;
    ensure!(a.anchor == anchor(&a.part, r), Error::Denied);
    let data = row(db, p, c, a).await?;
    let cell = &data["cells"][&a.selector.cell];
    ensure!(!cell.is_null(), "gap");
    if let Some(master) = cell["master_cell"].as_str() {
        let mut m = a.clone();
        m.anchor = cell["master_anchor"]
            .as_str()
            .ok_or_else(|| anyhow::anyhow!("gap"))?
            .to_owned();
        let block = row(db, p, c, &m)
            .await
            .map_err(|_| anyhow::anyhow!("gap"))?;
        let f = &block["cells"][master]["formula"];
        ensure!(
            f["attributes"]["si"] == cell["formula"]["attributes"]["si"]
                && f["source"].as_str().is_some_and(|s| !s.is_empty()),
            "gap"
        );
    }
    Ok(cell.clone())
}

pub async fn search(
    db: &mut PgConnection,
    p: &Permit,
    c: &HostCommand,
    base: &Address,
    term: &str,
) -> Result<Value> {
    ensure!(!term.is_empty(), Error::BadSchema);
    row(db, p, c, base).await?;
    // Fetch each physical block once together with its non-segment anchor keys,
    // avoiding 128x redundant decompression/parse per grouped block.
    let block_rows = query(
        "SELECT b.part::text, b.n, b.codec, b.body, b.raw_size, b.raw_sha::bytea, b.packed_sha::bytea,
                array_agg(a.ref::text ORDER BY a.ref) AS anchors,
                bool_and(readable(s.snap, a.ref) AND a.locator = b.bounds) AS all_readable
         FROM lib_snapshot s
         JOIN lib_block b USING(snap)
         JOIN lib_anchor a USING(snap, part, n)
         JOIN lib_gate g ON g.ready AND g.epoch=$1 AND g.space::text=$2
         WHERE s.rev=$3 AND s.snap=$4 AND s.state IN ('sealed','superseded') AND path_ok(s.rev)
           AND b.codec IN ('json1','zstd1') AND b.packed_sha=sha256(b.body)
           AND (b.codec='zstd1' OR (b.raw_sha=b.packed_sha AND b.raw_size=octet_length(b.body)))
         GROUP BY b.part, b.n, b.codec, b.body, b.raw_size, b.raw_sha, b.packed_sha
         ORDER BY b.part, b.n",
    )
    .bind(p.epoch)
    .bind(&base.space)
    .bind(&base.rev)
    .bind(&base.snap)
    .fetch_all(&mut *db)
    .await?;
    p.check()?;
    let denied: HashSet<&str> = p.denied_anchors.iter().map(String::as_str).collect();
    let mut hits = vec![];
    for br in block_rows {
        let part: String = br.try_get(0)?;
        let anchors: Vec<String> = br.try_get(7)?;
        let all_readable: bool = br.try_get(8)?;
        ensure!(all_readable, Error::Denied);
        for anc in &anchors {
            if anc
                .rsplit_once("-s")
                .is_some_and(|(_, n)| n.parse::<u32>().is_ok())
            {
                continue;
            }
            ensure!(!denied.contains(anc.as_str()), Error::Denied);
        }
        let raw_bytes = decode_block(
            br.try_get::<&str, _>(2)?,
            br.try_get::<&[u8], _>(3)?,
            br.try_get::<i32, _>(4)?,
            br.try_get::<&[u8], _>(5)?,
            br.try_get::<&[u8], _>(6)?,
        )?;
        let body: Value = serde_json::from_slice(&raw_bytes)?;
        let mut by_anchor: HashMap<String, &Value> = HashMap::new();
        for rec in records(&body) {
            let key = ref_key(&part, rec)?;
            by_anchor.insert(key, rec);
        }
        for anc in anchors {
            if anc
                .rsplit_once("-s")
                .is_some_and(|(_, n)| n.parse::<u32>().is_ok())
            {
                continue;
            }
            let rec = by_anchor.get(&anc).copied().context(Error::Corrupt)?;
            let mut a = base.clone();
            a.part = part.clone();
            a.anchor = anc;
            let owned_data;
            let data = if rec["segment"].is_null() {
                rec
            } else {
                owned_data = row(db, p, c, &a).await?;
                &owned_data
            };
            for (key, cell) in data["cells"]
                .as_object()
                .ok_or_else(|| anyhow::anyhow!(Error::Corrupt))?
            {
                if !cell["merge_origin"].is_null() && cell["merge_origin"] != *key {
                    continue;
                }
                let value = if cell["type"] == "s" {
                    &data["strings"][key]
                } else {
                    &cell["cache"]["lexeme"]
                };
                if value.as_str().is_some_and(|s| s.contains(term)) {
                    let (_, r) = coordinate(key)?;
                    ensure!(a.anchor == anchor(&a.part, r), Error::Denied);
                    a.selector.cell = key.clone();
                    if cell["master_cell"].is_string() {
                        read(db, p, c, &a).await?;
                    }
                    hits.push(json!(a));
                }
            }
        }
    }
    let gaps:Vec<Value>=query_scalar("SELECT jsonb_build_object('part',part,'reason',reason) FROM lib_part WHERE snap=$1 AND state='gap' ORDER BY ordinal").bind(&base.snap).fetch_all(db).await?;
    p.check()?;
    Ok(json!({"hits":hits,"gaps":gaps}))
}
