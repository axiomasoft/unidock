//! 3-tier advisory lock hierarchy (`1 -> 2 -> 3 -> 99`), PITR state queries, and MultiXact metrics.
use crate::*;

/// Advisory lock namespaces matching `migrations/pg19/011_gate_advisory_pitr_rls.sql`.
pub const NS_GLOBAL: i32 = 1;
pub const NS_TENANT: i32 = 2;
pub const NS_ROOT_DOC: i32 = 3;
pub const NS_OUTBOX: i32 = 99;
pub const TENANT_STRIPES: i32 = 16;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GatePitrState {
    pub space: String,
    pub incarnation_id: String,
    pub last_timeline_id: i32,
    pub acl_epoch: i64,
    pub epoch: i64,
    pub ready: bool,
    pub watermark: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct MultiXactStats {
    pub num_mxids: i64,
    pub members: i64,
}

pub async fn lock_global_shared(tx: &mut PgConnection) -> Result<()> {
    query("SELECT fs.gate_lock_global_shared()")
        .execute(tx)
        .await?;
    Ok(())
}

pub async fn lock_global_exclusive(tx: &mut PgConnection) -> Result<()> {
    query("SELECT fs.gate_lock_global_exclusive()")
        .execute(tx)
        .await?;
    Ok(())
}

pub async fn ensure_tenant_gate(tx: &mut PgConnection, tenant: &str) -> Result<i32> {
    Ok(query_scalar("SELECT fs.ensure_tenant_gate($1)")
        .bind(tenant)
        .fetch_one(tx)
        .await?)
}

pub async fn lock_tenant_shared(
    tx: &mut PgConnection,
    tenant_seq_id: i32,
    striped: bool,
) -> Result<()> {
    query("SELECT fs.gate_lock_tenant_shared($1, $2)")
        .bind(tenant_seq_id)
        .bind(striped)
        .execute(tx)
        .await?;
    Ok(())
}

pub async fn lock_tenant_exclusive(
    tx: &mut PgConnection,
    tenant_seq_id: i32,
    striped: bool,
) -> Result<()> {
    query("SELECT fs.gate_lock_tenant_exclusive($1, $2)")
        .bind(tenant_seq_id)
        .bind(striped)
        .execute(tx)
        .await?;
    Ok(())
}

pub async fn lock_doc_shared(tx: &mut PgConnection, tenant: &str, root_doc_id: &str) -> Result<()> {
    query("SELECT fs.gate_lock_doc_shared($1, $2)")
        .bind(tenant)
        .bind(root_doc_id)
        .execute(tx)
        .await?;
    Ok(())
}

pub async fn lock_doc_exclusive(
    tx: &mut PgConnection,
    tenant: &str,
    root_doc_id: &str,
) -> Result<()> {
    query("SELECT fs.gate_lock_doc_exclusive($1, $2)")
        .bind(tenant)
        .bind(root_doc_id)
        .execute(tx)
        .await?;
    Ok(())
}

pub async fn lock_outbox(tx: &mut PgConnection) -> Result<()> {
    query("SELECT fs.gate_lock_outbox()").execute(tx).await?;
    Ok(())
}

pub async fn read_gate_pitr_state(db: &mut PgConnection) -> Result<GatePitrState> {
    let row = query(
        "SELECT space::text, incarnation_id::text, last_timeline_id, acl_epoch, epoch, ready, watermark::text
         FROM fs.lib_gate WHERE singleton",
    )
    .fetch_one(db)
    .await?;
    Ok(GatePitrState {
        space: row.try_get(0)?,
        incarnation_id: row.try_get(1)?,
        last_timeline_id: row.try_get(2)?,
        acl_epoch: row.try_get(3)?,
        epoch: row.try_get(4)?,
        ready: row.try_get(5)?,
        watermark: row.try_get(6)?,
    })
}

pub async fn query_timeline_id(db: &mut PgConnection) -> Result<i32> {
    Ok(query_scalar("SELECT fs.current_timeline_id()")
        .fetch_one(db)
        .await?)
}

pub async fn record_timeline_id(db: &mut PgConnection, timeline_id: i32) -> Result<()> {
    query("SELECT fs.record_timeline($1)")
        .bind(timeline_id)
        .execute(db)
        .await?;
    Ok(())
}

pub async fn halt_gate_on_pitr(db: &mut PgConnection, reason: &str) -> Result<()> {
    query("SELECT fs.close_gate_pitr($1)")
        .bind(reason)
        .execute(db)
        .await?;
    Ok(())
}

pub async fn multixact_stats(db: &mut PgConnection) -> Result<MultiXactStats> {
    let row = query(
        "SELECT num_mxids::bigint, num_members::bigint FROM pg_catalog.pg_get_multixact_stats()",
    )
    .fetch_one(db)
    .await?;
    Ok(MultiXactStats {
        num_mxids: row.try_get(0)?,
        members: row.try_get(1)?,
    })
}
