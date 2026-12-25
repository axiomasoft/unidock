//! Trial PDF/image operations. The two stages share one contiguous part and one seal.
use crate::*;
use anyhow::Context;
use fasynthes_core::Permit;
use fasynthes_model::Error;

pub async fn add_ocr(db: &mut PgConnection, snap: &str, epoch: i64) -> Result<()> {
    let mut tx = db.begin().await?;
    query("SELECT guard($1)")
        .bind(epoch)
        .execute(&mut *tx)
        .await?;
    query(
        "INSERT INTO wrk_job(job,snap,part,stage,work_sha,epoch,state)
    SELECT j.job||'-ocr',j.snap,j.part,'ocr',sha256(j.work_sha||'ocr'::bytea),j.epoch,'ready'
    FROM wrk_job j JOIN lib_part p USING(snap,part) JOIN lib_snapshot s USING(snap)
    WHERE j.snap=$1 AND j.stage='read' AND j.epoch=$2 AND p.locator->>'ocr'='true'
    AND NOT EXISTS(SELECT FROM wrk_job x WHERE x.job=j.job||'-ocr' AND x.work_sha=sha256(j.work_sha||'ocr'::bytea))
    AND s.state='building' AND path_ok(s.rev) ON CONFLICT(job) DO NOTHING",
    )
    .bind(snap)
    .bind(epoch)
    .execute(&mut *tx)
    .await?;
    tx.commit().await?;
    Ok(())
}

pub struct Ticket {
    pub job: String,
    pub epoch: i64,
    pub fence: i64,
    pub part: String,
    pub snap: String,
}
pub async fn take(
    db: &mut PgConnection,
    snap: &str,
    part: &str,
    stage: &str,
    epoch: i64,
) -> Result<Ticket> {
    ensure!(matches!(stage, "read" | "ocr"), "stage");
    let mut tx = db.begin().await?;
    query("SELECT guard($1)")
        .bind(epoch)
        .execute(&mut *tx)
        .await?;
    let (job,fence)=sqlx::query_as("UPDATE wrk_job j SET state='leased',worker='pdf',fence=j.fence+1,
        expires=clock_timestamp()+interval '90 seconds' FROM lib_snapshot s JOIN lib_handler h ON h.spec=s.reader
        WHERE j.snap=s.snap AND j.snap=$1 AND j.part=$2 AND j.stage=$3 AND j.epoch=$4 AND j.run IS NULL
        AND j.state='ready' AND j.due<=clock_timestamp() AND s.state='building' AND path_ok(s.rev)
        AND h.status='enabled' AND ($3='read' OR EXISTS(SELECT FROM wrk_job x WHERE x.snap=j.snap
        AND x.part=j.part AND x.stage='read' AND x.state='done'))
        RETURNING j.job::text,j.fence")
        .bind(snap).bind(part).bind(stage).bind(epoch).fetch_one(&mut *tx).await?;
    tx.commit().await?;
    Ok(Ticket {
        job,
        fence,
        epoch,
        part: part.into(),
        snap: snap.into(),
    })
}

// Caller owns a single transaction through finish_part. A lost ACK is resolved on primary.
pub async fn store(
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    l: &Ticket,
    packets: &[Value],
    gap: Option<&str>,
) -> Result<()> {
    ensure!(!packets.is_empty() && packets.len() <= 4096, "empty stage");
    let mut n: i32 = query_scalar("SELECT count(*)::int FROM lib_block WHERE snap=$1 AND part=$2")
        .bind(&l.snap)
        .bind(&l.part)
        .fetch_one(&mut **tx)
        .await?;
    let work: String = query_scalar(
        "SELECT encode(work_sha,'hex') FROM wrk_job WHERE job=$1 AND snap=$2 AND part=$3",
    )
    .bind(&l.job)
    .bind(&l.snap)
    .bind(&l.part)
    .fetch_one(&mut **tx)
    .await?;
    static HEADER: std::sync::OnceLock<jsonschema::Validator> = std::sync::OnceLock::new();
    let schema = HEADER.get_or_init(|| {
        jsonschema::validator_for(
            &serde_json::from_str(include_str!("../../../../schemas/v1/block.json"))
                .expect("block schema"),
        )
        .expect("validator")
    });
    let (space,rev,loc):(String,String,Value)=sqlx::query_as("SELECT g.space::text,s.rev::text,p.locator FROM lib_gate g CROSS JOIN lib_snapshot s JOIN lib_part p USING(snap) WHERE s.snap=$1 AND p.part=$2 AND g.ready AND g.epoch=$3")
        .bind(&l.snap).bind(&l.part).bind(l.epoch).fetch_one(&mut **tx).await?;
    let mut hashes = vec![];
    for item in packets {
        let data = hex::decode(item["hex"].as_str().context("payload")?)?;
        ensure!(
            !data.is_empty() && data.len() <= 1048576 && hash(&data) == item["sha"],
            Error::Corrupt
        );
        let codec = item["codec"].as_str().context("codec")?;
        match codec {
            "png1" => ensure!(
                data.starts_with(b"\x89PNG\r\n\x1a\n") && data.ends_with(b"IEND\xaeB\x60\x82"),
                "png"
            ),
            "json1" => {
                let v: Value = serde_json::from_slice(&data)?;
                ensure!(
                    v["v"] == 1 && v["records"].as_array().is_some_and(|x| !x.is_empty()),
                    "json1"
                );
            }
            _ => anyhow::bail!("codec"),
        }
        let key = item["ref"].as_str().context("ref")?;
        ensure!(
            id(key) && key.starts_with(&format!("{}-", l.part)),
            "address"
        );
        let selector = &item["selector"];
        let refs = json!({(key):selector});
        let h = sha(&data);
        ensure!(
            selector["page"].as_u64().is_some() && selector["page"] == loc["page"]
                || selector["entry"].as_u64().is_some() && selector["entry"] == loc["entry"],
            "selector"
        );
        let anchors = json!([{"ref":key,"locator":selector}]);
        let header = json!({"v":1,"space":space,"rev":rev,"snap":l.snap,"part":l.part,"n":n,"codec":codec,
            "raw_size":data.len(),"packed_size":data.len(),"raw_sha":item["sha"],"packed_sha":item["sha"],
            "input_sha":work,"bounds":selector,"anchors":anchors});
        ensure!(schema.is_valid(&header), "block schema");
        hashes.push(json!([
            n,
            codec,
            work,
            data.len(),
            item["sha"],
            item["sha"],
            selector,
            hex::encode(digest(&anchors))
        ]));
        query("SELECT put($1,$2,'pdf',$3,$4,$5,$6,$7,$8,$9,$10)")
            .bind(l.epoch)
            .bind(&l.job)
            .bind(l.fence)
            .bind(n)
            .bind(codec)
            .bind(data.len() as i32)
            .bind(&h)
            .bind(data)
            .bind(selector)
            .bind(refs)
            .execute(&mut **tx)
            .await?;

        n += 1;
    }
    query("SELECT finish_part($1,$2,'pdf',$3,$4,$5,$6,$7)")
        .bind(l.epoch)
        .bind(&l.job)
        .bind(l.fence)
        .bind(n)
        .bind(if gap.is_some() { "gap" } else { "stored" })
        .bind(gap)
        .bind(digest(&json!([l.job, loc, hashes, gap])))
        .execute(&mut **tx)
        .await?;
    Ok(())
}

pub async fn remaining(
    db: &mut PgConnection,
    snap: &str,
    epoch: i64,
) -> Result<Vec<(String, String)>> {
    let mut tx = db.begin().await?;
    query("SELECT guard($1)")
        .bind(epoch)
        .execute(&mut *tx)
        .await?;
    query("SELECT reap(job,work_sha) FROM wrk_job WHERE snap=$1 AND run IS NULL AND state='leased' AND expires<=clock_timestamp()")
        .bind(snap).execute(&mut *tx).await?;
    let valid:bool=query_scalar("SELECT EXISTS(SELECT FROM lib_snapshot s WHERE s.snap=$1 AND path_ok(s.rev)) AND
       NOT EXISTS(SELECT FROM lib_part p WHERE p.snap=$1 AND (p.state<>'pending' AND
         p.blocks<>(SELECT count(*) FROM lib_block b WHERE b.snap=p.snap AND b.part=p.part)
       OR p.state='pending' AND NOT EXISTS(SELECT FROM wrk_job j WHERE j.snap=p.snap AND j.part=p.part AND j.state<>'done'))) AND
       NOT EXISTS(SELECT FROM lib_block b WHERE b.snap=$1 AND NOT (
         b.packed_sha=sha256(b.body) AND (b.codec='zstd1' OR (b.raw_sha=b.packed_sha AND b.raw_size=octet_length(b.body)))
         AND EXISTS(SELECT FROM lib_anchor a WHERE (a.snap,a.part,a.n)=(b.snap,b.part,b.n) AND a.locator=b.bounds)
         AND EXISTS(SELECT FROM wrk_event e WHERE (e.snap,e.part,e.n)=(b.snap,b.part,b.n) AND e.proof=b.raw_sha AND e.kind='block.stored')
         AND EXISTS(SELECT FROM wrk_job j WHERE j.snap=b.snap AND j.part=b.part AND j.work_sha=b.input_sha AND j.state='done')))")
         .bind(snap).fetch_one(&mut *tx).await?;
    ensure!(valid, Error::Corrupt);
    let rows = sqlx::query_as(
        "SELECT j.part::text,j.stage FROM wrk_job j JOIN lib_part p USING(snap,part)
      WHERE j.snap=$1 AND j.run IS NULL AND j.state<>'done' ORDER BY p.ordinal,j.stage DESC",
    )
    .bind(snap)
    .fetch_all(&mut *tx)
    .await?;
    tx.commit().await?;
    Ok(rows)
}

pub async fn read(
    db: &mut PgConnection,
    p: &Permit,
    c: &HostCommand,
    a: &Address<Value>,
) -> Result<Vec<u8>> {
    ensure!(
        a.v == 1 && !p.denied_anchors.contains(&a.anchor),
        Error::Denied
    );
    resolve(db, c, &a.rev, p).await?;
    let row = query("SELECT b.codec,b.body,b.raw_size,b.raw_sha::bytea,b.packed_sha::bytea FROM lib_snapshot s JOIN lib_anchor a USING(snap) JOIN lib_block b USING(snap,part,n)
        JOIN lib_gate g ON g.ready AND g.epoch=$1 AND g.space::text=$2 WHERE s.rev=$3 AND s.snap=$4 AND a.part=$5 AND a.ref=$6
        AND a.locator=$7 AND a.locator=b.bounds AND s.state='sealed' AND path_ok(s.rev) AND readable(s.snap,a.ref)
        AND b.codec IN ('json1','zstd1','png1') AND b.packed_sha=sha256(b.body)
        AND (b.codec='zstd1' OR (b.raw_size=octet_length(b.body) AND b.raw_sha=b.packed_sha))")
        .bind(p.epoch).bind(&a.space).bind(&a.rev).bind(&a.snap).bind(&a.part).bind(&a.anchor).bind(&a.selector)
        .fetch_one(db).await?;
    p.check()?;
    let codec: &str = row.try_get(0)?;
    let raw = if codec == "png1" {
        row.try_get::<Vec<u8>, _>(1)?
    } else {
        blocks::decode_block(
            codec,
            row.try_get::<&[u8], _>(1)?,
            row.try_get::<i32, _>(2)?,
            row.try_get::<&[u8], _>(3)?,
            row.try_get::<&[u8], _>(4)?,
        )?
    };
    Ok(raw)
}
