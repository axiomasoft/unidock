use crate::*;
use unidock_model::Error;

/// A denied permit alone may mean expiry or an unavailable authority. Only a
/// closed database path warrants a permanent transition for this revision.
pub async fn abort_revoked(db: &mut PgConnection, rev: &str) -> Result<bool> {
    let mut tx = db.begin().await?;
    crate::gate::lock_global_exclusive(&mut tx).await?;
    let (epoch, denied): (i64, bool) = sqlx::query_as(
        "SELECT epoch, NOT fs.path_ok($1) FROM fs.lib_gate WHERE singleton AND ready",
    )
    .bind(rev)
    .fetch_one(&mut *tx)
    .await?;
    if denied {
        close_revoked(&mut tx, epoch, Some(rev)).await?;
    }
    tx.commit().await?;
    Ok(denied)
}

// Caller holds the global exclusive lock. Include descendants and builds
// interrupted before the first job was planned.
async fn close_revoked(db: &mut PgConnection, epoch: i64, rev: Option<&str>) -> Result<()> {
    let snaps: Vec<String> = query_scalar(
        "SELECT snap::text FROM fs.lib_snapshot
         WHERE state='building' AND ($1::text IS NULL OR rev=$1) AND NOT fs.path_ok(rev)",
    )
    .bind(rev)
    .fetch_all(&mut *db)
    .await?;
    for snap in snaps {
        crate::blocks::abort_building_snapshot(db, epoch, &snap, "revoked").await?;
    }
    Ok(())
}

/// A stale backup may only advance from a verified prefix of the authority log.
pub async fn reconcile(db: &mut PgConnection, entries: &[Denial]) -> Result<()> {
    let mut tx = db.begin().await?;
    crate::gate::lock_global_exclusive(&mut tx).await?;
    let (epoch, mark): (i64, String) = sqlx::query_as("SELECT epoch,watermark::text FROM lib_gate")
        .fetch_one(&mut *tx)
        .await?;
    let start = usize::try_from(epoch - 1)?;
    ensure!(
        start <= entries.len() && checkpoint(&entries[..start]) == (epoch, mark),
        Error::Journal
    );
    for (i, d) in entries.iter().enumerate().skip(start) {
        let (source, kind, key, version) = d.fields()?;
        query(include_str!("../../sql/revoke.sql"))
            .bind(source)
            .bind(kind)
            .bind(key)
            .bind(version)
            .bind(i as i64 + 2)
            .bind(sha(&d.0))
            .execute(&mut *tx)
            .await?;
    }
    if start < entries.len() {
        let (epoch, mark) = checkpoint(entries);
        query("UPDATE lib_gate SET epoch=$1,watermark=$2,catalog_epoch=catalog_epoch+1,acl_epoch=acl_epoch+1")
            .bind(epoch)
            .bind(mark)
            .execute(&mut *tx)
            .await?;
    }
    // pending_read excludes revoked paths, so the queue cannot revisit these
    // builds after a restart. Also cover reconciliation of an existing prefix.
    // When gate.ready is false (e.g. halted/PITR), defer abort until recovery
    // because abort_building_snapshot enforces fs.guard(p_epoch).
    let gate_ready: bool = query_scalar("SELECT ready FROM lib_gate")
        .fetch_one(&mut *tx)
        .await?;
    if gate_ready {
        close_revoked(&mut tx, entries.len() as i64 + 1, None).await?;
    }
    tx.commit().await?;
    Ok(())
}
