//! Operator checks share the same volume binding with the build failure path.
use anyhow::{Context, Result, ensure};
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

async fn metadata(db: &mut PgConnection, name: &str, state: &str) -> Result<(i64, Vec<u8>)> {
    let rows = sqlx::query_as::<_, (i64, Vec<u8>, String)>(
        "SELECT bytes,sha::bytea,state FROM fs.lib_replica JOIN fs.lib_blob USING(sha)
         WHERE object_id=$1 FOR UPDATE OF lib_replica",
    )
    .bind(name)
    .fetch_all(db)
    .await?;
    let [(size, sha, actual)] = rows.as_slice() else {
        anyhow::bail!(Error::Originals);
    };
    ensure!(actual == state, Error::Originals);
    Ok((*size, sha.clone()))
}

pub(crate) async fn mark_lost(db: &mut PgConnection, root: &Path, name: &str) -> Result<()> {
    let mut tx = db.begin().await?;
    let space = volume(&mut tx, root).await?;
    let (size, sha) = metadata(&mut tx, name, "held").await?;
    // Recheck the file under the row lock. Journal I/O errors or a concurrent
    // repair must never turn a healthy replica into a lost one.
    if !valid(root, name, size, &sha, true)? {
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
    Ok(())
}

pub async fn verify(db: &mut PgConnection, root: &Path, full: bool) -> Result<()> {
    volume(db, root).await?;
    let replicas: Vec<(String, i64, Vec<u8>)> = sqlx::query_as(
        "SELECT object_id::text,bytes,sha::bytea FROM fs.lib_replica JOIN fs.lib_blob USING(sha)
         WHERE state='held'",
    )
    .fetch_all(&mut *db)
    .await?;
    for (name, size, sha) in replicas {
        if !valid(root, &name, size, &sha, full)? {
            mark_lost(db, root, &name).await?;
            anyhow::bail!(Error::Originals);
        }
    }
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
    let (size, sha) = metadata(&mut tx, name, "lost").await?;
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
