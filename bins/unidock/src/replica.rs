//! Operator checks share the same volume binding with the build failure path.
mod ingress;
mod report;
use anyhow::{Context, Result, ensure};
pub use ingress::CheckedIngress;
pub use report::{SCAN_FILE, ScanReport};
use sqlx::{Connection, PgConnection, query, query_scalar};
use std::fs::{self, File};
use std::io::{ErrorKind, Read};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;
use unidock_model::{Error, MAX_ORIGINAL, hash_reader, id};

fn open(path: &Path) -> std::io::Result<File> {
    File::options()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
}

pub fn check_space(marker: &Path, space: &str) -> Result<()> {
    let file = open(marker).context(Error::Originals)?;
    ensure!(file.metadata()?.is_file(), Error::Originals);
    let mut value = Vec::new();
    file.take(space.len() as u64 + 1).read_to_end(&mut value)?;
    ensure!(value == space.as_bytes(), Error::Originals);
    Ok(())
}

async fn volume(db: &mut PgConnection, root: &Path) -> Result<String> {
    let space: String = query_scalar("SELECT space::text FROM fs.lib_gate")
        .fetch_one(db)
        .await?;
    check_space(&root.join("space"), &space)?;
    Ok(space)
}

fn valid(root: &Path, name: &str, size: i64, expected: &[u8], full: bool) -> Result<bool> {
    ensure!(id(name) && name != "space", Error::Originals);
    let path = root.join(name);
    let meta = match fs::symlink_metadata(&path) {
        Ok(meta) => meta,
        Err(e) if e.kind() == ErrorKind::NotFound => return Ok(false),
        Err(e) => return Err(e.into()),
    };
    if !meta.is_file() || meta.len() != size as u64 || meta.len() > MAX_ORIGINAL {
        return Ok(false);
    }
    if !full {
        return Ok(true);
    }
    let file = open(&path)?;
    let same_file = |other: fs::Metadata| {
        other.is_file()
            && other.len() == meta.len()
            && (other.dev(), other.ino(), other.ctime(), other.ctime_nsec())
                == (meta.dev(), meta.ino(), meta.ctime(), meta.ctime_nsec())
    };
    ensure!(same_file(file.metadata()?), Error::Originals);
    let actual = hash_reader(file.take(meta.len() + 1))?;
    ensure!(same_file(fs::symlink_metadata(path)?), Error::Originals);
    Ok(actual == hex::encode(expected))
}

async fn metadata(
    db: &mut PgConnection,
    name: &str,
    state: &str,
    known_sha: Option<&[u8]>,
) -> Result<(i64, Vec<u8>)> {
    let rows = sqlx::query_as::<_, (i64, Vec<u8>, String)>(
        "SELECT bytes,sha::bytea,state FROM fs.lib_replica JOIN fs.lib_blob USING(sha)
         WHERE object_id=$1 AND ($2::bytea IS NULL OR sha=$2) FOR UPDATE OF lib_replica",
    )
    .bind(name)
    .bind(known_sha)
    .fetch_all(db)
    .await?;
    let [(size, sha, actual)] = rows.as_slice() else {
        anyhow::bail!(Error::Originals);
    };
    ensure!(actual == state, Error::Originals);
    Ok((*size, sha.clone()))
}

pub(crate) async fn mark_lost(db: &mut PgConnection, root: &Path, name: &str) -> Result<()> {
    mark_missing(db, root, name, None).await.map(|_| ())
}

async fn mark_missing(
    db: &mut PgConnection,
    root: &Path,
    name: &str,
    known_sha: Option<&[u8]>,
) -> Result<bool> {
    let mut tx = db.begin().await?;
    let space = volume(&mut tx, root).await?;
    let (size, sha) = metadata(&mut tx, name, "held", known_sha).await?;
    // Recheck the file under the row lock. Journal I/O errors or a concurrent
    // repair must never turn a healthy replica into a lost one.
    let missing = !valid(root, name, size, &sha, true)?;
    if missing {
        check_space(&root.join("space"), &space)?;
        query(
            "UPDATE fs.lib_replica SET state='lost' WHERE state='held' AND object_id=$1 AND sha=$2",
        )
        .bind(name)
        .bind(sha)
        .execute(&mut *tx)
        .await?;
    }
    tx.commit().await?;
    Ok(missing)
}

const PAGE: usize = 512;

#[derive(Default, Debug)]
pub struct Scan {
    pub checked: u64,
    pub missing: u64,
}

/// A held replica inserted behind the cursor is covered by the next pass.
/// Do not hold a transaction, PDP permit or journal lock across filesystem I/O.
async fn scan(
    db: &mut PgConnection,
    root: &Path,
    full: bool,
    mut cancelled: impl FnMut() -> bool,
) -> Result<Option<Scan>> {
    let space = volume(db, root).await?;
    let end: Option<(String, String, String)> = sqlx::query_as(
        "SELECT store::text, object_id::text, ver::text FROM fs.lib_replica
         ORDER BY store DESC,object_id DESC,ver DESC LIMIT 1",
    )
    .fetch_optional(&mut *db)
    .await?;
    let Some(end) = end else {
        return Ok(Some(Scan::default()));
    };
    let mut cursor = (String::new(), String::new(), String::new());
    let mut result = Scan::default();
    loop {
        if cancelled() {
            return Ok(None);
        }
        let batch: Vec<(String, String, String, i64, Vec<u8>)> = sqlx::query_as(
            "SELECT r.store::text,r.object_id::text,r.ver::text,b.bytes,r.sha::bytea
             FROM fs.lib_replica r JOIN fs.lib_blob b USING(sha)
             WHERE r.state='held' AND (r.store,r.object_id,r.ver)>($1,$2,$3)
             AND (r.store,r.object_id,r.ver)<=($5,$6,$7)
             ORDER BY r.store,r.object_id,r.ver LIMIT $4",
        )
        .bind(&cursor.0)
        .bind(&cursor.1)
        .bind(&cursor.2)
        .bind(PAGE as i64)
        .bind(&end.0)
        .bind(&end.1)
        .bind(&end.2)
        .fetch_all(&mut *db)
        .await?;
        let last = batch.len() < PAGE;
        for (store, name, version, size, sha) in batch {
            if !valid(root, &name, size, &sha, full)? {
                result.missing += u64::from(mark_missing(db, root, &name, Some(&sha)).await?);
            }
            result.checked += 1;
            cursor = (store, name, version);
        }
        if last {
            break;
        }
    }
    check_space(&root.join("space"), &space)?;
    Ok(Some(result))
}

pub async fn verify(db: &mut PgConnection, root: &Path, full: bool) -> Result<()> {
    let complete = scan(db, root, full, || false)
        .await?
        .context(Error::Originals)?;
    ensure!(complete.missing == 0, Error::Originals);
    if full {
        let intact: bool =
            query_scalar("SELECT NOT EXISTS(SELECT FROM fs.lib_replica WHERE state='lost')")
                .fetch_one(db)
                .await?;
        ensure!(intact, Error::Originals);
    }
    Ok(())
}

pub async fn restore(db: &mut PgConnection, root: &Path, epoch: i64, name: &str) -> Result<()> {
    ensure!(id(name) && name != "space", Error::BadSchema);
    let mut tx = db.begin().await?;
    unidock_pg::gate::lock_global_exclusive(&mut tx).await?;
    let space = volume(&mut tx, root).await?;
    let (size, sha) = metadata(&mut tx, name, "lost", None).await?;
    ensure!(valid(root, name, size, &sha, true)?, Error::Originals);
    check_space(&root.join("space"), &space)?;
    let restored: bool = query_scalar("SELECT fs.restore_replica($1,$2::text::uuid,$3,$4,$5)")
        .bind(epoch)
        .bind(space)
        .bind(name)
        .bind(sha)
        .bind(size)
        .fetch_one(&mut *tx)
        .await?;
    ensure!(restored, Error::Originals);
    tx.commit().await?;
    Ok(())
}
