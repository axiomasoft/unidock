use crate::*;
// The acquisition itself is the durable queue entry, including after a lost COMMIT reply.
pub async fn next(db: &mut PgConnection) -> Result<Option<String>> {
    next_skipping(db, &[]).await
}

pub async fn next_skipping(db: &mut PgConnection, skip_revs: &[String]) -> Result<Option<String>> {
    Ok(next_attempt(db, skip_revs).await?.map(|(rev, _)| rev))
}

/// Snapshot the selected revision and its request generation together.
pub async fn next_attempt(
    db: &mut PgConnection,
    skip_revs: &[String],
) -> Result<Option<(String, i64)>> {
    Ok(sqlx::query_as(include_str!("../../sql/next.sql"))
        .bind(skip_revs)
        .fetch_optional(db)
        .await?)
}

/// Count only the current build's indexed (snap, part, n) keys. A later
/// operator-requested rebuild must never grant progress to an old attempt.
pub async fn committed_blocks(db: &mut PgConnection, rev: &str, generation: i64) -> Result<i64> {
    Ok(query_scalar(
        "SELECT count(*) FROM lib_snapshot s JOIN lib_block b USING (snap)
         WHERE s.rev = $1 AND s.state = 'building'
           AND (SELECT count(*) FROM wrk_rebuild WHERE rev=$1) = $2",
    )
    .bind(rev)
    .bind(generation)
    .fetch_one(db)
    .await?)
}

/// True if still pending. The fifth failure and the audited abort are atomic.
pub async fn defer_read(
    db: &mut PgConnection,
    rev: &str,
    reason: &str,
    reader: &Value,
    fault_id: &str,
    generation: i64,
) -> Result<bool> {
    let mut tx = db.begin().await?;
    crate::gate::lock_global_exclusive(&mut tx).await?;
    let current: i64 = query_scalar("SELECT count(*) FROM wrk_rebuild WHERE rev=$1")
        .bind(rev)
        .fetch_one(&mut *tx)
        .await?;
    if current != generation {
        tx.rollback().await?;
        return Ok(false);
    }
    let pending = query_scalar("SELECT fs.defer_read($1,$2,$3,$4)")
        .bind(rev)
        .bind(reason)
        .bind(digest(reader))
        .bind(fault_id)
        .fetch_one(&mut *tx)
        .await?;
    tx.commit().await?;
    Ok(pending)
}

// The exclusive writer holds /journal. The previous child has exited or lost
// its pipe, and never had database credentials. Reclaim only its read leases.
pub async fn recover(db: &mut PgConnection) -> Result<()> {
    query(include_str!("../../sql/recover.sql"))
        .execute(db)
        .await?;
    Ok(())
}
pub async fn interrupted_count(db: &mut PgConnection, rev: &str, reason: &str) -> Result<u64> {
    let res = query(include_str!("../../sql/interrupt.sql"))
        .bind(rev)
        .bind(reason)
        .execute(db)
        .await?;
    Ok(res.rows_affected())
}
pub async fn interrupted(db: &mut PgConnection, rev: &str, reason: &str) -> Result<()> {
    let _ = interrupted_count(db, rev, reason).await?;
    Ok(())
}

/// Reclaims expired `leased` jobs that have no attempt past `not_sent`.
/// Jobs with an armed/sent attempt remain in reconciliation per D07.
pub async fn reap_expired(db: &mut PgConnection, proof: &[u8]) -> Result<u64> {
    let mut tx = sqlx::Connection::begin(db).await?;
    let candidates: Vec<String> = query_scalar(
        "SELECT j.job FROM fs.wrk_job j
         WHERE j.state = 'leased'
           AND j.expires <= clock_timestamp()
           AND NOT EXISTS (
               SELECT 1 FROM fs.wrk_attempt a
               WHERE a.job = j.job AND a.transport <> 'not_sent'
           )
         ORDER BY j.expires ASC
         LIMIT 64
         FOR UPDATE OF j SKIP LOCKED",
    )
    .fetch_all(&mut *tx)
    .await?;
    let mut reaped = 0u64;
    for (i, job_id) in candidates.iter().enumerate() {
        let sp = format!("reap_{i}");
        query(&format!("SAVEPOINT {sp}")).execute(&mut *tx).await?;
        match query("SELECT fs.reap($1, $2)")
            .bind(job_id)
            .bind(proof)
            .execute(&mut *tx)
            .await
        {
            Ok(_) => {
                query(&format!("RELEASE SAVEPOINT {sp}"))
                    .execute(&mut *tx)
                    .await?;
                reaped += 1;
            }
            Err(_) => {
                query(&format!("ROLLBACK TO SAVEPOINT {sp}"))
                    .execute(&mut *tx)
                    .await?;
            }
        }
    }
    tx.commit().await?;
    Ok(reaped)
}

/// Pending revisions include unavailable replicas. The worker must additionally
/// find a held original before it can claim one.
pub async fn metrics(db: &mut PgConnection) -> Result<Value> {
    Ok(query_scalar(include_str!("../../sql/metrics.sql"))
        .fetch_one(db)
        .await?)
}

/// Extended `observability/1` metrics snapshot (expired leases, dead tuples,
/// xmin horizon, goodput vs attempts, consumer lag).
pub async fn observability(db: &mut PgConnection) -> Result<Value> {
    Ok(query_scalar(include_str!("../../sql/observability.sql"))
        .fetch_one(db)
        .await?)
}
