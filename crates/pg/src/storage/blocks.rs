use crate::*;
use anyhow::Context;
use unidock_core::Permit;
pub use unidock_core::blocks::{
    BlockCodec, MAX_PACKED_BLOCK_BYTES, MAX_RAW_BLOCK_BYTES, bounds, refs,
};
use unidock_model::Error;
const ZSTD_LEVEL: i32 = 3;

pub fn encode_block(codec: BlockCodec, raw: &[u8]) -> Result<Vec<u8>> {
    ensure!(
        !raw.is_empty() && raw.len() <= MAX_RAW_BLOCK_BYTES,
        Error::Limit
    );
    let packed = match codec {
        BlockCodec::Json1 => raw.to_vec(),
        BlockCodec::Zstd1 => zstd::bulk::compress(raw, ZSTD_LEVEL).map_err(|_| Error::Corrupt)?,
    };
    ensure!(
        !packed.is_empty() && packed.len() <= MAX_PACKED_BLOCK_BYTES,
        Error::Limit
    );
    Ok(packed)
}

pub fn decode_block(
    codec: &str,
    body: &[u8],
    raw_size: i32,
    raw_sha: &[u8],
    packed_sha: &[u8],
) -> Result<Vec<u8>> {
    ensure!(
        raw_size > 0
            && (raw_size as usize) <= MAX_RAW_BLOCK_BYTES
            && !body.is_empty()
            && body.len() <= MAX_PACKED_BLOCK_BYTES
            && sha(body) == packed_sha,
        Error::Corrupt
    );
    let raw = match codec {
        "json1" => {
            ensure!(
                body.len() == raw_size as usize && raw_sha == packed_sha,
                Error::Corrupt
            );
            body.to_vec()
        }
        "zstd1" => {
            let decoded =
                zstd::bulk::decompress(body, raw_size as usize).map_err(|_| Error::Corrupt)?;
            ensure!(decoded.len() == raw_size as usize, Error::Corrupt);
            decoded
        }
        _ => anyhow::bail!(Error::Corrupt),
    };
    ensure!(sha(&raw) == raw_sha, Error::Corrupt);
    Ok(raw)
}

pub async fn start(
    db: &mut PgConnection,
    c: &HostCommand,
    r: &Accepted,
    p: &Permit,
    spec: &Value,
) -> Result<(String, String)> {
    ensure!(resolve(db, c, &r.rev, p).await? == r.doc, Error::Denied);
    let mut tx = db.begin().await?;
    query("SELECT guard($1)")
        .bind(p.epoch)
        .execute(&mut *tx)
        .await?;
    let object=query_scalar("SELECT object_id::text FROM lib_replica WHERE sha=$1 AND state='held' ORDER BY object_id LIMIT 1").bind(hex::decode(&c.sha)?).fetch_one(&mut *tx).await?;
    let snap=query_scalar("INSERT INTO lib_snapshot(snap,rev,reader,build_key,state,inventory)
 SELECT uuidv7()::text,$1,spec,$3,'building','unknown' FROM lib_handler WHERE spec=$2 AND status='enabled' AND kind='reader'
 ON CONFLICT(build_key) DO UPDATE SET state='building' WHERE lib_snapshot.state='building'
 AND lib_snapshot.reader=excluded.reader AND lib_snapshot.rev=excluded.rev RETURNING snap::text")
 .bind(&r.rev).bind(digest(spec)).bind(digest(&json!([r.rev,c.sha,spec]))).fetch_one(&mut *tx).await?;
    p.check()?;
    tx.commit().await?;
    Ok((snap, object))
}
pub struct Lease {
    pub part: String,
    pub done: bool,
    pub job: String,
    pub fence: i64,
    pub epoch: i64,
}
pub async fn plan(db: &mut PgConnection, snap: &str, locators: &[Value], epoch: i64) -> Result<()> {
    let mut tx = db.begin().await?;
    query("SELECT guard($1)")
        .bind(epoch)
        .execute(&mut *tx)
        .await?;
    let saved: Vec<(String, Value)> =
        sqlx::query_as("SELECT part::text,locator FROM lib_part WHERE snap=$1 ORDER BY ordinal")
            .bind(snap)
            .fetch_all(&mut *tx)
            .await?;
    ensure!(
        !locators.is_empty() && (saved.is_empty() || saved.len() == locators.len()),
        Error::CursorConflict
    );
    for (i, loc) in locators.iter().enumerate() {
        let part = loc["part"]
            .as_str()
            .map(str::to_owned)
            .unwrap_or_else(|| format!("sheet{}", i + 1));
        ensure!(id(&part), "part");
        if !saved.is_empty() {
            ensure!(
                saved[i].0 == part && saved[i].1 == *loc,
                Error::CursorConflict
            );
            continue;
        }
        query("INSERT INTO lib_part(snap,part,ordinal,locator,acl,state) VALUES($1,$2,$3,$4,'acl','pending')").bind(snap).bind(&part).bind(i as i64).bind(loc).execute(&mut *tx).await?;
        query("INSERT INTO wrk_job(job,snap,part,stage,work_sha,epoch,state) VALUES($1,$2,$3,'read',$4,$5,'ready')").bind(format!("{snap}-{part}")).bind(snap).bind(&part).bind(digest(&json!([snap,part,loc]))).bind(epoch).execute(&mut *tx).await?;
    }
    tx.commit().await?;
    Ok(())
}
pub async fn claim(db: &mut PgConnection, epoch: i64, expected: &str) -> Result<Lease> {
    let mut tx = db.begin().await?;
    query("SELECT guard($1)")
        .bind(epoch)
        .execute(&mut *tx)
        .await?;
    let (part,mut fence,state):(String,i64,String)=sqlx::query_as(
        "SELECT part::text,fence,j.state FROM wrk_job j JOIN lib_snapshot s USING(snap) JOIN lib_handler h ON h.spec=s.reader
         WHERE job=$1 AND j.epoch=$2 AND stage='read' AND j.run IS NULL AND path_ok(s.rev)
         AND s.state='building' AND h.status='enabled' AND j.state IN ('ready','done') AND j.due<=clock_timestamp()
         AND NOT EXISTS(SELECT FROM wrk_dependency d JOIN wrk_job p ON p.job=d.prior WHERE d.job=j.job AND p.state<>'done') FOR UPDATE OF j")
        .bind(expected).bind(epoch).fetch_one(&mut *tx).await?;
    let done = state == "done";
    if !done {
        fence=query_scalar("UPDATE wrk_job SET worker='worker',fence=fence+1,state='leased',expires=clock_timestamp()+interval '60 seconds' WHERE job=$1 RETURNING fence")
        .bind(expected).fetch_one(&mut *tx).await?;
    }
    tx.commit().await?;
    Ok(Lease {
        job: expected.to_owned(),
        part,
        done,
        fence,
        epoch,
    })
}

// Check the entire committed prefix, including the independent event and reverse addresses.
// A replay never writes or allocates another event for this prefix.
pub async fn prefix(db: &mut PgConnection, l: &Lease) -> Result<Vec<(String, Value)>> {
    let rows=sqlx::query("SELECT b.n,encode(b.raw_sha,'hex'),b.bounds,
        b.input_sha=j.work_sha AND b.codec IN ('json1','zstd1') AND b.packed_sha=sha256(b.body)
        AND (b.codec='zstd1' OR (b.raw_sha=b.packed_sha AND octet_length(b.body)=b.raw_size))
        AND EXISTS(SELECT FROM wrk_event e WHERE (e.snap,e.part,e.n)=(b.snap,b.part,b.n)
        AND e.proof=b.raw_sha AND kind='block.stored') AND bool_and(a.locator=b.bounds),
        jsonb_object_agg(a.ref,a.locator),b.codec,b.body,b.raw_size,b.raw_sha::bytea,b.packed_sha::bytea
        FROM wrk_job j JOIN lib_block b USING(snap,part) LEFT JOIN lib_anchor a USING(snap,part,n)
        WHERE job=$1 GROUP BY b.snap,b.part,b.n,j.work_sha ORDER BY b.n")
        .bind(&l.job).fetch_all(db).await?;
    rows.into_iter()
        .enumerate()
        .map(|(i, r)| {
            ensure!(
                r.try_get::<i32, _>(0)? == i as i32 && r.try_get::<bool, _>(3)?,
                Error::Corrupt
            );
            decode_block(
                r.try_get::<&str, _>(5)?,
                r.try_get::<&[u8], _>(6)?,
                r.try_get::<i32, _>(7)?,
                r.try_get::<&[u8], _>(8)?,
                r.try_get::<&[u8], _>(9)?,
            )?;
            Ok((r.try_get(1)?, r.try_get(4)?))
        })
        .collect()
}
pub async fn put(
    db: &mut PgConnection,
    l: &Lease,
    n: i32,
    row: &Value,
    locator: &Value,
    cut: Cut,
) -> Result<String> {
    put_with_codec(db, l, n, row, locator, BlockCodec::Json1, cut).await
}
pub async fn put_with_codec(
    db: &mut PgConnection,
    l: &Lease,
    n: i32,
    row: &Value,
    locator: &Value,
    codec: BlockCodec,
    cut: Cut,
) -> Result<String> {
    let raw = serde_json::to_vec(row)?;
    ensure!(raw.len() <= MAX_RAW_BLOCK_BYTES, Error::Limit);
    let packed = encode_block(codec, &raw)?;
    let raw_sha = sha(&raw);
    let packed_sha = sha(&packed);
    let anchors = refs(&l.part, row, locator)?;
    let mut tx = db.begin().await?;
    let eid: String = query_scalar("SELECT put($1,$2,'worker',$3,$4,$5,$6,$7,$8,$9,$10)::text")
        .bind(l.epoch)
        .bind(&l.job)
        .bind(l.fence)
        .bind(n)
        .bind(codec.as_str())
        .bind(raw.len() as i32)
        .bind(&raw_sha)
        .bind(&packed)
        .bind(bounds(row))
        .bind(&anchors)
        .fetch_one(&mut *tx)
        .await?;
    if cut == Cut::BeforeCommit {
        tx.rollback().await?;
        anyhow::bail!(Error::UnknownCommit)
    }
    tx.commit().await?;
    ensure!(cut != Cut::AfterCommit, Error::UnknownCommit);
    let check_row = query("SELECT b.codec,b.body,b.raw_size,b.raw_sha::bytea,b.packed_sha::bytea,b.bounds=$3 AND (SELECT jsonb_object_agg(ref,locator) FROM lib_anchor a WHERE (a.snap,a.part,a.n)=(b.snap,b.part,b.n))=$4
 FROM wrk_job j JOIN lib_block b USING(snap,part) WHERE j.job=$1 AND n=$2")
        .bind(&l.job).bind(n).bind(locator).bind(anchors).fetch_one(db).await?;
    ensure!(check_row.try_get::<bool, _>(5)?, Error::Corrupt);
    let decoded = decode_block(
        check_row.try_get::<&str, _>(0)?,
        check_row.try_get::<&[u8], _>(1)?,
        check_row.try_get::<i32, _>(2)?,
        check_row.try_get::<&[u8], _>(3)?,
        check_row.try_get::<&[u8], _>(4)?,
    )?;
    ensure!(
        decoded == raw && check_row.try_get::<&[u8], _>(4)? == packed_sha.as_slice(),
        Error::Corrupt
    );
    Ok(eid)
}
pub async fn finish(
    db: &mut PgConnection,
    l: &Lease,
    proofs: &[String],
    loc: &Value,
    gap: Option<&str>,
) -> Result<()> {
    let state = if gap.is_some() {
        "gap"
    } else if proofs.is_empty() {
        "empty"
    } else {
        "stored"
    };
    let reason = gap.or_else(|| proofs.is_empty().then_some("verified_empty"));
    let proof = digest(&json!([l.job, loc, proofs, state, reason]));
    if l.done {
        let ok:bool=query_scalar("SELECT stage_proof=$2 AND stage_result=$3 AND reason IS NOT DISTINCT FROM $4 FROM wrk_job WHERE job=$1 AND state='done'")
            .bind(&l.job).bind(proof).bind(state).bind(reason).fetch_one(db).await?;
        ensure!(ok, Error::CursorConflict);
        return Ok(());
    }
    query("SELECT finish_part($1,$2,'worker',$3,$4,$5,$6,$7)")
        .bind(l.epoch)
        .bind(&l.job)
        .bind(l.fence)
        .bind(proofs.len() as i32)
        .bind(state)
        .bind(reason)
        .bind(proof)
        .execute(db)
        .await?;
    Ok(())
}
pub async fn seal(
    db: &mut PgConnection,
    snap: &str,
    rev: &str,
    epoch: i64,
    end: &Value,
    partial: bool,
) -> Result<()> {
    let count = end["count"]
        .as_i64()
        .ok_or_else(|| anyhow::anyhow!("End"))?;
    let mut tx = db.begin().await?;
    if !partial {
        // Acquire FOR UPDATE upfront to avoid FOR SHARE -> FOR UPDATE lock-upgrade deadlocks.
        query("SELECT 1 FROM lib_gate FOR UPDATE")
            .execute(&mut *tx)
            .await?;
    }
    let proofs: Vec<Vec<u8>> =
        query_scalar("SELECT proof::bytea FROM lib_part WHERE snap=$1 ORDER BY ordinal")
            .bind(snap)
            .fetch_all(&mut *tx)
            .await?;
    ensure!(count == proofs.len() as i64, "count");
    let (reader,original):(Vec<u8>,Vec<u8>)=sqlx::query_as("SELECT s.reader::bytea,r.sha::bytea FROM lib_snapshot s JOIN lib_revision r USING(rev) JOIN lib_handler h ON h.spec=s.reader WHERE s.snap=$1 AND s.rev=$2 AND h.status='enabled' AND h.kind='reader'")
        .bind(snap).bind(rev).fetch_one(&mut *tx).await?;
    query("SELECT seal($1,$2,$3,$4,$5,$6)")
        .bind(epoch)
        .bind(snap)
        .bind(digest(&json!([
            rev,
            reader,
            original,
            proofs,
            end,
            partial.then_some("unknown_tail")
        ])))
        .bind(digest(&end["inventory"]))
        .bind(count)
        .bind(partial.then_some("unknown_tail"))
        .execute(&mut *tx)
        .await?;
    let has_head: bool = query_scalar("SELECT EXISTS(SELECT FROM lib_head WHERE rev=$1)")
        .bind(rev)
        .fetch_one(&mut *tx)
        .await?;
    if !partial && !has_head {
        query("SELECT promote($1,$2,$3,NULL)")
            .bind(epoch)
            .bind(rev)
            .bind(snap)
            .execute(&mut *tx)
            .await?;
    }
    tx.commit().await?;
    Ok(())
}
async fn packet(db: &mut PgConnection, p: &Permit, c: &HostCommand, a: &Address) -> Result<Value> {
    ensure!(a.v == 1, Error::BadSchema);
    ensure!(!p.denied_anchors.contains(&a.anchor), Error::Denied);
    resolve(db, c, &a.rev, p).await?;
    let r=query("SELECT b.codec,b.body,b.raw_size,b.raw_sha::bytea,b.packed_sha::bytea FROM lib_snapshot s JOIN lib_anchor a USING(snap) JOIN lib_block b USING(snap,part,n)
 JOIN lib_gate g ON g.ready AND g.epoch=$1 AND g.space::text=$2
 WHERE s.rev=$3 AND s.snap=$4 AND a.part=$5 AND a.ref=$6 AND s.state='sealed' AND path_ok(s.rev) AND readable(s.snap,a.ref)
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
    let refs: Vec<(String, String)> =
        sqlx::query_as("SELECT part::text,ref::text FROM lib_anchor WHERE snap=$1 ORDER BY part,n")
            .bind(&base.snap)
            .fetch_all(&mut *db)
            .await?;
    let mut hits = vec![];
    for (part, anchor) in refs {
        if anchor
            .rsplit_once("-s")
            .is_some_and(|(_, n)| n.parse::<u32>().is_ok())
        {
            continue;
        }
        let mut a = base.clone();
        a.part = part;
        a.anchor = anchor;
        let data = row(db, p, c, &a).await?;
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
                a.selector.cell = key.clone();
                read(db, p, c, &a).await?;
                hits.push(json!(a));
            }
        }
    }
    let gaps:Vec<Value>=query_scalar("SELECT jsonb_build_object('part',part,'reason',reason) FROM lib_part WHERE snap=$1 AND state='gap' ORDER BY ordinal").bind(&base.snap).fetch_all(db).await?;
    p.check()?;
    Ok(json!({"hits":hits,"gaps":gaps}))
}
