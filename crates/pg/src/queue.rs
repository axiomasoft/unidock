use super::*;
// The acquisition itself is the durable queue entry, including after a lost COMMIT reply.
pub async fn next(db: &mut PgConnection) -> Result<Option<String>> {
    Ok(query_scalar(include_str!("../sql/next.sql"))
        .fetch_optional(db)
        .await?)
}

// The exclusive writer holds /journal. The previous child has exited or lost
// its pipe, and never had database credentials. Reclaim only its read leases.
pub async fn recover(db: &mut PgConnection) -> Result<()> {
    query(include_str!("../sql/recover.sql"))
        .execute(db)
        .await?;
    Ok(())
}
pub async fn interrupted(db: &mut PgConnection, rev: &str, reason: &str) -> Result<()> {
    query(include_str!("../sql/interrupt.sql"))
        .bind(rev)
        .bind(reason)
        .execute(db)
        .await?;
    Ok(())
}
