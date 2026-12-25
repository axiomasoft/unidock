//! PostgreSQL adapter for D12 extension registration and policy rollback.
//! Pure spec/digest/narrowing logic lives in `fasynthes_core::extensions`.
use crate::*;
pub use fasynthes_core::extensions::{ExtensionSpec, evaluate_narrowing};
use fasynthes_model::Error;

/// Registers a versioned, narrowing-only D12 extension under the current policy epoch.
pub async fn register_extension(
    db: &mut PgConnection,
    epoch: i64,
    spec: &ExtensionSpec,
    actor: &str,
) -> Result<Vec<u8>> {
    spec.validate(actor)?;
    let spec_sha = spec.digest();
    let registered: Vec<u8> =
        query_scalar("SELECT register_extension($1,$2,$3,$4,$5,$6,$7,$8,$9)::bytea")
            .bind(epoch)
            .bind(&spec_sha)
            .bind(&spec.family)
            .bind(&spec.version)
            .bind(&spec.kind)
            .bind(&spec.rules_version)
            .bind(&spec.result_schema)
            .bind(&spec.manifest)
            .bind(actor)
            .fetch_one(db)
            .await?;
    Ok(registered)
}

/// Rolls back the active policy version while strictly bumping `gate.epoch` (D12).
pub async fn rollback_policy(
    db: &mut PgConnection,
    epoch: i64,
    target_policy_sha: &[u8],
    actor: &str,
    watermark: &str,
    reason: &str,
    proof: &[u8],
) -> Result<i64> {
    ensure!(
        target_policy_sha.len() == 32
            && proof.len() == 32
            && id(actor)
            && id(watermark)
            && id(reason),
        Error::BadSchema
    );
    let next_epoch: i64 = query_scalar("SELECT rollback_policy($1,$2,$3,$4,$5,$6)")
        .bind(epoch)
        .bind(target_policy_sha)
        .bind(actor)
        .bind(watermark)
        .bind(reason)
        .bind(proof)
        .fetch_one(db)
        .await?;
    Ok(next_epoch)
}
