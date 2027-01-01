//! Snapshot lifecycle and block storage write path (`start`, `plan`, `claim`, `prefix`, `put`, `finish`, `seal`).

use super::{decode_block, encode_block};
use crate::*;
use unidock_core::Permit;
use unidock_core::blocks::{BlockCodec, MAX_PACKED_BLOCK_BYTES, MAX_RAW_BLOCK_BYTES, bounds, refs};
use unidock_model::Error;

pub async fn abort_building_snapshot(
    db: &mut PgConnection,
    epoch: i64,
    snap: &str,
    reason: &str,
) -> Result<bool> {
    Ok(query_scalar("SELECT fs.abort_building_snapshot($1,$2,$3)")
        .bind(epoch)
        .bind(snap)
        .bind(reason)
        .fetch_one(db)
        .await?)
}

pub async fn transfer_snapshot_epoch(db: &mut PgConnection, epoch: i64, snap: &str) -> Result<i32> {
    Ok(query_scalar("SELECT fs.transfer_snapshot_epoch($1,$2)")
        .bind(epoch)
        .bind(snap)
        .fetch_one(db)
        .await?)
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
    // A rebuild is an explicit, preallocated build. Never fall through to a
    // normal build if the registered reader changed after the preview.
    let requested: Option<(String, Vec<u8>)> = sqlx::query_as(
        "SELECT s.snap::text,s.reader::bytea FROM wrk_rebuild b JOIN lib_snapshot s USING(snap,rev)
         WHERE s.rev=$1 AND s.state='building' FOR UPDATE OF s",
    )
    .bind(&r.rev)
    .fetch_optional(&mut *tx)
    .await?;
    let snap = if let Some((snap, reader)) = requested {
        ensure!(reader == digest(spec), Error::Configuration);
        snap
    } else {
        query_scalar("INSERT INTO lib_snapshot(snap,rev,reader,build_key,state,inventory)
         SELECT uuidv7()::text,$1,spec,$3,'building','unknown' FROM lib_handler WHERE spec=$2 AND status='enabled' AND kind='reader'
         AND NOT EXISTS (SELECT FROM wrk_rebuild WHERE rev=$1)
         ON CONFLICT(build_key) DO UPDATE SET state='building' WHERE lib_snapshot.state='building'
         AND lib_snapshot.reader=excluded.reader AND lib_snapshot.rev=excluded.rev RETURNING snap::text")
         .bind(&r.rev).bind(digest(spec)).bind(digest(&json!([r.rev,c.sha,spec]))).fetch_one(&mut *tx).await?
    };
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
    // Completed parts retain their original epoch. Replay only verifies their prefix and proof.
    let (part,mut fence,state):(String,i64,String)=sqlx::query_as(
        "SELECT part::text,fence,j.state FROM wrk_job j JOIN lib_snapshot s USING(snap) JOIN lib_handler h ON h.spec=s.reader
         WHERE job=$1 AND (j.epoch=$2 OR (j.state='done' AND j.epoch<$2))
         AND stage='read' AND j.run IS NULL AND path_ok(s.rev)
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
    let mut tx = db.begin().await?;
    query("SELECT fs.guard($1)")
        .bind(l.epoch)
        .execute(&mut *tx)
        .await?;
    let allowed: bool = query_scalar(
        "SELECT s.state='building' AND fs.path_ok(s.rev)
         FROM fs.wrk_job j JOIN fs.lib_snapshot s USING(snap) WHERE j.job=$1",
    )
    .bind(&l.job)
    .fetch_one(&mut *tx)
    .await?;
    ensure!(allowed, Error::Denied);
    let rows=sqlx::query("SELECT b.n,encode(b.raw_sha,'hex'),b.bounds,
        b.input_sha=j.work_sha AND b.codec IN ('json1','zstd1') AND b.packed_sha=sha256(b.body)
        AND (b.codec='zstd1' OR (b.raw_sha=b.packed_sha AND octet_length(b.body)=b.raw_size))
        AND EXISTS(SELECT FROM wrk_event e WHERE (e.snap,e.part,e.n)=(b.snap,b.part,b.n)
        AND e.proof=b.raw_sha AND kind='block.stored') AND bool_and(a.locator=b.bounds),
        jsonb_object_agg(a.ref,a.locator),b.codec,b.body,b.raw_size,b.raw_sha::bytea,b.packed_sha::bytea
        FROM wrk_job j JOIN lib_block b USING(snap,part) LEFT JOIN lib_anchor a USING(snap,part,n)
        WHERE job=$1 GROUP BY b.snap,b.part,b.n,j.work_sha ORDER BY b.n")
        .bind(&l.job).fetch_all(&mut *tx).await?;
    tx.commit().await?;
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
    let raw = serde_json::to_vec(row)?;
    let codec = BlockCodec::Json1.select_for_write(raw.len());
    put_with_codec(db, l, n, row, locator, codec, cut).await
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
    let codec = codec.select_for_write(raw.len());
    ensure!(raw.len() <= MAX_RAW_BLOCK_BYTES, Error::Limit);
    let packed = encode_block(codec, &raw)?;
    let raw_sha = sha(&raw);
    let packed_sha = sha(&packed);
    let anchors = refs(&l.part, row, locator)?;
    put_encoded_with_codec(
        db,
        l,
        n,
        codec,
        raw.len(),
        &raw_sha,
        &packed,
        &packed_sha,
        locator,
        &bounds(row),
        &anchors,
        cut,
    )
    .await
}

/// Persists a pre-encoded block without re-serializing or re-compressing, then verifies
/// committed metadata, anchors, and PG-side `sha256(b.body)` without pulling `body` back.
#[allow(clippy::too_many_arguments)]
pub async fn put_encoded_with_codec(
    db: &mut PgConnection,
    l: &Lease,
    n: i32,
    codec: BlockCodec,
    raw_len: usize,
    raw_sha: &[u8],
    packed: &[u8],
    packed_sha: &[u8],
    locator: &Value,
    row_bounds: &Value,
    anchors: &Value,
    cut: Cut,
) -> Result<String> {
    ensure!(
        raw_len <= MAX_RAW_BLOCK_BYTES
            && !packed.is_empty()
            && packed.len() <= MAX_PACKED_BLOCK_BYTES,
        Error::Limit
    );
    let mut tx = db.begin().await?;
    let eid: String = query_scalar("SELECT put($1,$2,'worker',$3,$4,$5,$6,$7,$8,$9,$10)::text")
        .bind(l.epoch)
        .bind(&l.job)
        .bind(l.fence)
        .bind(n)
        .bind(codec.as_str())
        .bind(raw_len as i32)
        .bind(raw_sha)
        .bind(packed)
        .bind(row_bounds)
        .bind(anchors)
        .fetch_one(&mut *tx)
        .await?;
    if cut == Cut::BeforeCommit {
        tx.rollback().await?;
        anyhow::bail!(Error::UnknownCommit)
    }
    tx.commit().await?;
    ensure!(cut != Cut::AfterCommit, Error::UnknownCommit);
    let ok: bool = query_scalar(
        "SELECT b.codec=$3 AND b.raw_size=$4 AND b.raw_sha=$5 AND b.packed_sha=$6
                AND b.packed_sha=sha256(b.body) AND b.bounds=$7
                AND (SELECT jsonb_object_agg(ref,locator) FROM lib_anchor a
                     WHERE (a.snap,a.part,a.n)=(b.snap,b.part,b.n))=$8
         FROM wrk_job j JOIN lib_block b USING(snap,part)
         WHERE j.job=$1 AND b.n=$2",
    )
    .bind(&l.job)
    .bind(n)
    .bind(codec.as_str())
    .bind(raw_len as i32)
    .bind(raw_sha)
    .bind(packed_sha)
    .bind(locator)
    .bind(anchors)
    .fetch_one(db)
    .await?;
    ensure!(ok, Error::Corrupt);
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
        // Acquire global advisory lock upfront to avoid shared -> exclusive upgrade deadlocks.
        crate::gate::lock_global_exclusive(&mut tx).await?;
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
    if !partial {
        let prior: Option<Option<String>> =
            query_scalar("SELECT previous::text FROM wrk_rebuild WHERE snap=$1 AND rev=$2")
                .bind(snap)
                .bind(rev)
                .fetch_optional(&mut *tx)
                .await?;
        if prior.is_some()
            || !query_scalar::<_, bool>("SELECT EXISTS(SELECT FROM lib_head WHERE rev=$1)")
                .bind(rev)
                .fetch_one(&mut *tx)
                .await?
        {
            query("SELECT promote($1,$2,$3,$4)")
                .bind(epoch)
                .bind(rev)
                .bind(snap)
                .bind(prior.flatten())
                .execute(&mut *tx)
                .await?;
        }
    }
    tx.commit().await?;
    Ok(())
}
