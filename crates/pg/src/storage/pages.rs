//! Trial PDF/image operations. New `png1` and oversized payloads (`> 1 MiB`)
//! are stored out-of-line in `lib_blob` + `lib_ir_raster_ref` with a `< 512 B`
//! inline descriptor in `lib_block`; legacy `png1` archive rows remain readable.
use crate::*;
use anyhow::Context;
use std::io::{Read, Write};
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use unidock_core::Permit;
use unidock_core::blocks::{
    BlockCodec, MAX_AFFINE_ERR_MPT, MAX_RAW_BLOCK_BYTES, build_blob_descriptor, is_blob_descriptor,
};
use unidock_model::Error;

pub const MAX_BLOB_READ_BYTES: u64 = 64 << 20;
static BLOB_TMP_SEQ: AtomicU64 = AtomicU64::new(0);

#[cfg(all(
    target_os = "linux",
    any(
        target_arch = "aarch64",
        target_arch = "arm",
        target_arch = "powerpc",
        target_arch = "powerpc64"
    )
))]
const O_NOFOLLOW: i32 = 0o100000;
#[cfg(all(
    target_os = "linux",
    not(any(
        target_arch = "aarch64",
        target_arch = "arm",
        target_arch = "powerpc",
        target_arch = "powerpc64"
    ))
))]
const O_NOFOLLOW: i32 = 0o400000;
#[cfg(not(target_os = "linux"))]
const O_NOFOLLOW: i32 = 0x0100;

fn normalize_lexical(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for comp in path.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other.as_os_str()),
        }
    }
    out
}

fn is_system_tmp_path(path: &Path) -> bool {
    let norm = normalize_lexical(path);
    norm == Path::new("/tmp")
        || norm.starts_with(Path::new("/tmp"))
        || norm == Path::new("/var/tmp")
        || norm.starts_with(Path::new("/var/tmp"))
}

fn reject_system_tmp(path: &Path) -> Result<()> {
    ensure!(!is_system_tmp_path(path), Error::Configuration);
    let mut probe = Some(path);
    while let Some(cur) = probe {
        if cur.exists() {
            let canon = std::fs::canonicalize(cur)?;
            ensure!(!is_system_tmp_path(&canon), Error::Configuration);
            break;
        }
        probe = cur.parent();
    }
    Ok(())
}

pub fn blob_volume_dir() -> Result<PathBuf> {
    let dir = if let Some(val) = std::env::var_os("UNIDOCK_BLOB_DIR") {
        PathBuf::from(val)
    } else if let Some(val) = std::env::var_os("UNIDOCK_TEST_TMP") {
        PathBuf::from(val).join("lib_blob")
    } else if let Some(val) = std::env::var_os("TMPDIR") {
        PathBuf::from(val).join("lib_blob")
    } else {
        anyhow::bail!(Error::Configuration);
    };
    reject_system_tmp(&dir)?;
    if !dir.exists() {
        use std::os::unix::fs::DirBuilderExt;
        std::fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&dir)?;
    }
    let canon = std::fs::canonicalize(&dir)?;
    ensure!(!is_system_tmp_path(&canon), Error::Configuration);
    Ok(canon)
}

fn read_blob_from_dir(dir: &Path, blob_sha_hex: &str) -> Result<Vec<u8>> {
    use std::os::unix::fs::OpenOptionsExt;
    let path = dir.join(blob_sha_hex);
    let f = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(O_NOFOLLOW)
        .open(&path)?;
    let mut data = Vec::new();
    f.take(MAX_BLOB_READ_BYTES + 1).read_to_end(&mut data)?;
    ensure!(data.len() as u64 <= MAX_BLOB_READ_BYTES, Error::Limit);
    ensure!(hash(&data) == blob_sha_hex, Error::Corrupt);
    Ok(data)
}

pub fn write_blob_bytes(blob_sha_hex: &str, data: &[u8]) -> Result<()> {
    ensure!(
        blob_sha_hex.len() == 64 && blob_sha_hex.bytes().all(|b| b.is_ascii_hexdigit()),
        Error::BadSchema
    );
    ensure!(data.len() as u64 <= MAX_BLOB_READ_BYTES, Error::Limit);
    let dir = blob_volume_dir()?;
    let target = dir.join(blob_sha_hex);
    if target.exists() {
        let _ = read_blob_from_dir(&dir, blob_sha_hex)?;
        return Ok(());
    }
    let seq = BLOB_TMP_SEQ.fetch_add(1, Ordering::Relaxed);
    let tmp = dir.join(format!(".tmp-{blob_sha_hex}-{}-{seq}", std::process::id()));
    let write_res = (|| -> Result<()> {
        use std::os::unix::fs::OpenOptionsExt;
        let mut f = std::fs::OpenOptions::new()
            .create_new(true)
            .write(true)
            .mode(0o600)
            .custom_flags(O_NOFOLLOW)
            .open(&tmp)?;
        f.write_all(data)?;
        f.sync_all()?;
        Ok(())
    })();
    if let Err(e) = write_res {
        let _ = std::fs::remove_file(&tmp);
        return Err(e);
    }
    if let Err(e) = std::fs::rename(&tmp, &target) {
        let _ = std::fs::remove_file(&tmp);
        return Err(e.into());
    }
    std::fs::File::open(&dir)?.sync_all()?;
    Ok(())
}

pub fn read_blob_bytes(blob_sha_hex: &str) -> Result<Vec<u8>> {
    ensure!(
        blob_sha_hex.len() == 64 && blob_sha_hex.bytes().all(|b| b.is_ascii_hexdigit()),
        Error::BadSchema
    );
    let dir = blob_volume_dir()?;
    read_blob_from_dir(&dir, blob_sha_hex)
}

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
        let raw_sha_hex = hash(&data);
        ensure!(
            !data.is_empty() && raw_sha_hex == item["sha"],
            Error::Corrupt
        );
        let codec_in = item["codec"].as_str().context("codec")?;
        let key = item["ref"].as_str().context("ref")?;
        ensure!(
            id(key) && key.starts_with(&format!("{}-", l.part)),
            "address"
        );
        let selector = &item["selector"];
        let refs = json!({(key):selector});
        ensure!(
            selector["page"].as_u64().is_some() && selector["page"] == loc["page"]
                || selector["entry"].as_u64().is_some() && selector["entry"] == loc["entry"],
            "selector"
        );
        let anchors = json!([{"ref":key,"locator":selector}]);

        let out_of_line = codec_in == "png1" || data.len() > MAX_RAW_BLOCK_BYTES;
        let (store_codec, store_raw_len, store_raw_sha, store_packed, media_type) = if out_of_line {
            let mt = match codec_in {
                "png1" => {
                    ensure!(
                        data.starts_with(b"\x89PNG\r\n\x1a\n")
                            && data.ends_with(b"IEND\xaeB\x60\x82"),
                        "png"
                    );
                    "image/png"
                }
                "zstd1" => "application/zstd",
                _ => "application/json+zstd",
            };
            let err_mpt = item["affine_err_mpt"].as_i64().unwrap_or(0) as i32;
            ensure!(
                (0..=MAX_AFFINE_ERR_MPT).contains(&err_mpt),
                Error::BadSchema
            );
            write_blob_bytes(&raw_sha_hex, &data)?;
            let blob_sha = sha(&data);
            query("SELECT fs.register_raster_blob($1, $2)")
                .bind(&blob_sha)
                .bind(data.len() as i64)
                .execute(&mut **tx)
                .await?;
            let desc =
                build_blob_descriptor(&raw_sha_hex, mt, data.len() as u64, "lib_blob", err_mpt)?;
            let desc_bytes = serde_json::to_vec(&desc)?;
            let desc_sha = sha(&desc_bytes);
            (
                BlockCodec::Json1.as_str(),
                desc_bytes.len(),
                desc_sha,
                desc_bytes,
                Some((blob_sha, mt, err_mpt)),
            )
        } else {
            let chosen = match codec_in {
                "json1" => {
                    let v: Value = serde_json::from_slice(&data)?;
                    ensure!(
                        v["v"] == 1 && v["records"].as_array().is_some_and(|x| !x.is_empty()),
                        "json1"
                    );
                    BlockCodec::Json1.select_for_write(data.len())
                }
                "zstd1" => BlockCodec::Zstd1,
                _ => anyhow::bail!("codec"),
            };
            let packed = if codec_in == "zstd1" {
                data.clone()
            } else {
                blocks::encode_block(chosen, &data)?
            };
            (chosen.as_str(), data.len(), sha(&data), packed, None)
        };

        let store_raw_hex = hex::encode(&store_raw_sha);
        let store_packed_hex = hash(&store_packed);
        let header = json!({"v":1,"space":space,"rev":rev,"snap":l.snap,"part":l.part,"n":n,"codec":store_codec,
            "raw_size":store_raw_len,"packed_size":store_packed.len(),"raw_sha":store_raw_hex,"packed_sha":store_packed_hex,
            "input_sha":work,"bounds":selector,"anchors":anchors});
        ensure!(schema.is_valid(&header), "block schema");
        hashes.push(json!([
            n,
            store_codec,
            work,
            store_raw_len,
            store_raw_hex,
            store_packed_hex,
            selector,
            hex::encode(digest(&anchors))
        ]));
        query("SELECT put($1,$2,'pdf',$3,$4,$5,$6,$7,$8,$9,$10)")
            .bind(l.epoch)
            .bind(&l.job)
            .bind(l.fence)
            .bind(n)
            .bind(store_codec)
            .bind(store_raw_len as i32)
            .bind(&store_raw_sha)
            .bind(store_packed)
            .bind(selector)
            .bind(refs)
            .execute(&mut **tx)
            .await?;

        if let Some((blob_sha, mt, err_mpt)) = media_type {
            let meta = json!({"selector": selector});
            ir::upsert_raster_ref(
                tx,
                &ir::RasterRefInput {
                    snap: &l.snap,
                    part: &l.part,
                    anchor_ref: key,
                    blob_sha: &blob_sha,
                    media_type: mt,
                    raw_bytes: data.len() as i64,
                    width_px: None,
                    height_px: None,
                    dpi: None,
                    affine_err_mpt: err_mpt,
                    storage_volume: "lib_blob",
                    metadata: &meta,
                },
            )
            .await?;
        }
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
        .fetch_one(&mut *db).await?;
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
    if codec != "png1"
        && let Ok(val) = serde_json::from_slice::<Value>(&raw)
        && is_blob_descriptor(&val)
    {
        let blob_sha_hex = val["blob_sha"].as_str().context(Error::Corrupt)?;
        let raw_bytes = val["raw_bytes"].as_u64().context(Error::Corrupt)?;
        let blob_sha = hex::decode(blob_sha_hex)?;
        let allowed: bool = query_scalar(
            "SELECT EXISTS(
                SELECT FROM fs.lib_ir_raster_ref rr
                JOIN fs.lib_blob bl ON bl.sha = rr.blob_sha
                WHERE rr.snap = $1 AND rr.part = $2 AND rr.anchor_ref = $3
                  AND rr.blob_sha = $4 AND NOT bl.blocked
             )",
        )
        .bind(&a.snap)
        .bind(&a.part)
        .bind(&a.anchor)
        .bind(&blob_sha)
        .fetch_one(&mut *db)
        .await?;
        ensure!(allowed, Error::Denied);
        let bytes = read_blob_bytes(blob_sha_hex)?;
        ensure!(bytes.len() as u64 == raw_bytes, Error::Corrupt);
        return Ok(bytes);
    }
    Ok(raw)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_system_tmp_variants_and_symlink_blobs() {
        for bad in ["/tmp", "//tmp", "/tmp/sub", "/var/tmp/sub", "/a/../tmp/x"] {
            assert!(is_system_tmp_path(Path::new(bad)), "expected bad: {bad}");
        }
        assert!(!is_system_tmp_path(Path::new(
            "/home/user/project/tmp/lib_blob"
        )));

        let dir = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../target")
            .join(format!("test-blob-nofollow-{}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        let payload = b"blob-content";
        let sha_hex = hash(payload);
        let real_path = dir.join("real");
        let link_path = dir.join(&sha_hex);
        let _ = std::fs::remove_file(&link_path);
        std::fs::write(&real_path, payload).unwrap();
        std::os::unix::fs::symlink(&real_path, &link_path).unwrap();
        assert!(read_blob_from_dir(&dir, &sha_hex).is_err());
        let _ = std::fs::remove_dir_all(&dir);
    }
}
