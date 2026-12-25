use crate::storage::Pool;
use crate::*;
use fasynthes_model::Error;

pub(crate) async fn seed(
    db: &mut PgConnection,
    keep: Value,
    handlers: &[(&str, &str, Value)],
) -> Result<String> {
    query("INSERT INTO pol_version VALUES($1,$1,NULL,$2,'init')")
        .bind(digest(&keep))
        .bind(keep.clone())
        .execute(&mut *db)
        .await?;
    let space: String = query_scalar(
        "INSERT INTO lib_gate(space,epoch,ready,watermark,policy_sha)
         VALUES(uuidv7(),1,false,'w1',$1) RETURNING space::text",
    )
    .bind(digest(&keep))
    .fetch_one(&mut *db)
    .await?;
    for (family, kind, m) in handlers {
        query("INSERT INTO lib_handler VALUES($1,$2,'1',$3,$4,'staged')")
            .bind(digest(m))
            .bind(family)
            .bind(kind)
            .bind(m)
            .execute(&mut *db)
            .await?;
    }

    Ok(space)
}

pub async fn initialize(
    db: &mut PgConnection,
    manifest: Value,
    config: &Value,
    pools: &[Pool],
) -> Result<String> {
    let mut tx = db.begin().await?;
    query("SELECT pg_advisory_xact_lock(192003)")
        .execute(&mut *tx)
        .await?;
    if let Some(space) = query_scalar("SELECT space::text FROM lib_gate WHERE policy_sha=$1")
        .bind(digest(config))
        .fetch_optional(&mut *tx)
        .await?
    {
        tx.commit().await?;
        return Ok(space);
    }
    let space = seed(&mut tx, config.clone(), &[("office", "reader", manifest)]).await?;
    for pool in pools {
        let capacity = pool.capacity.unwrap_or(Pool::DEFAULT_BYTES);
        ensure!(capacity > 0, Error::Configuration);
        query("INSERT INTO lib_resource_pool (pool, capacity) VALUES($1,$2)")
            .bind(&pool.source)
            .bind(capacity)
            .execute(&mut *tx)
            .await?;
    }
    sqlx::raw_sql(
        "UPDATE lib_handler SET status='enabled' WHERE status='staged'; UPDATE lib_gate SET ready=true",
    )
    .execute(&mut *tx)
    .await?;
    tx.commit().await?;
    Ok(space)
}
