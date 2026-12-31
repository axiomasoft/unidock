use crate::*;
// The acquisition itself is the durable queue entry, including after a lost COMMIT reply.
pub async fn next(db: &mut PgConnection) -> Result<Option<String>> {
    Ok(query_scalar(include_str!("../../sql/next.sql"))
        .fetch_optional(db)
        .await?)
}

/// Returns the next pending revision excluding temporarily deferred `skip_revs`.
pub async fn next_skipping(db: &mut PgConnection, skip_revs: &[String]) -> Result<Option<String>> {
    if skip_revs.is_empty() {
        return next(db).await;
    }
    Ok(query_scalar(
        "SELECT q.rev::text
         FROM pending_read AS q
         WHERE NOT (q.rev::text = ANY($1::text[]))
           AND EXISTS (
               SELECT FROM lib_revision AS r
               JOIN lib_replica AS u USING (sha)
               WHERE r.rev = q.rev AND u.state = 'held'
           )
         ORDER BY q.received_at, q.rev
         LIMIT 1",
    )
    .bind(skip_revs)
    .fetch_optional(db)
    .await?)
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
