//! Administrative storage accounting. No original bytes are opened here.
use crate::*;
use fasynthes_model::Error;

pub async fn usage(db: &mut PgConnection) -> Result<Value> {
    Ok(query_scalar(include_str!("../../sql/storage.sql"))
        .fetch_one(db)
        .await?)
}

pub struct Pool {
    pub source: String,
    /// Unspecified capacity preserves an existing installation's quota.
    pub capacity: Option<i64>,
}

impl Pool {
    pub const DEFAULT_BYTES: i64 = 16 << 20;
}

pub async fn verify(db: &mut PgConnection, pools: &[Pool]) -> Result<()> {
    for pool in pools {
        if let Some(capacity) = pool.capacity {
            let matches: bool = query_scalar(
                "SELECT EXISTS(SELECT FROM lib_resource_pool WHERE pool=$1 AND capacity=$2)",
            )
            .bind(&pool.source)
            .bind(capacity)
            .fetch_one(&mut *db)
            .await?;
            ensure!(matches, Error::Configuration);
        }
    }
    Ok(())
}

/// Call only inside the offline registration transaction, under the writer lock.
pub async fn resize(tx: &mut sqlx::Transaction<'_, sqlx::Postgres>, pools: &[Pool]) -> Result<()> {
    for pool in pools {
        if let Some(capacity) = pool.capacity {
            let changed = query(
                "UPDATE lib_resource_pool SET capacity=$2 WHERE pool=$1 AND allocated <= $2 AND $2 > 0",
            )
            .bind(&pool.source)
            .bind(capacity)
            .execute(&mut **tx)
            .await?;
            ensure!(changed.rows_affected() == 1, Error::Limit);
        }
    }
    Ok(())
}
