use crate::*;
use unidock_model::Error;

/// A stale backup may only advance from a verified prefix of the authority log.
pub async fn reconcile(db: &mut PgConnection, entries: &[Denial]) -> Result<()> {
    let mut tx = db.begin().await?;
    crate::gate::lock_global_exclusive(&mut tx).await?;
    let (epoch, mark): (i64, String) =
        sqlx::query_as("SELECT epoch,watermark::text FROM lib_gate")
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
    tx.commit().await?;
    Ok(())
}
