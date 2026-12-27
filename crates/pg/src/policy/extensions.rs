//! PostgreSQL adapter for D12 extension registration and policy rollback.
//! Pure spec/digest/narrowing logic lives in `unidock_core::extensions`.
use crate::*;
pub use unidock_core::extensions::{ExtensionSpec, PgSessionScope, ProvEdge, evaluate_narrowing};
use unidock_model::Error;

/// Applies transaction-local PostgreSQL RLS GUCs strictly from a verified Biscuit `PgSessionScope`.
pub async fn apply_biscuit_rls_scope(db: &mut PgConnection, scope: &PgSessionScope) -> Result<()> {
    ensure!(
        !scope.allowed_revs().is_empty()
            && id(scope.tenant_id())
            && scope.allowed_revs().iter().all(|rev| id(rev)),
        Error::Denied
    );
    let revs_csv = scope
        .allowed_revs()
        .iter()
        .cloned()
        .collect::<Vec<_>>()
        .join(",");
    sqlx::query("SELECT set_config('app.tenant_id', $1, true)")
        .bind(scope.tenant_id())
        .execute(&mut *db)
        .await?;
    sqlx::query("SELECT set_config('app.allowed_revs', $1, true)")
        .bind(&revs_csv)
        .execute(&mut *db)
        .await?;
    sqlx::query("SELECT set_config('app.require_rev_scope', 'on', true)")
        .execute(&mut *db)
        .await?;
    Ok(())
}

/// Persists a verified `DomainModule v2` derived artifact and its PROV-DM lineage edges.
#[allow(clippy::too_many_arguments)]
pub async fn persist_derived_artifact(
    db: &mut PgConnection,
    scope: &PgSessionScope,
    module_version: &str,
    dag_merkle_sha256: &[u8],
    coverage_balanced: bool,
    payload: &serde_json::Value,
    lineage_edges: &[ProvEdge],
    parent_artifact_ids: &[&str],
) -> Result<String> {
    ensure!(
        coverage_balanced
            && dag_merkle_sha256.len() == 32
            && id(scope.tenant_id())
            && id(scope.module_family())
            && id(module_version)
            && id(scope.task_id())
            && payload.is_object(),
        Error::BadSchema
    );
    ensure!(
        !lineage_edges.is_empty() || !parent_artifact_ids.is_empty(),
        Error::Denied
    );
    for edge in lineage_edges {
        let rev = edge.source_rev.as_deref().unwrap_or("");
        ensure!(
            !rev.is_empty() && scope.allowed_revs().contains(rev),
            Error::Denied
        );
    }
    let artifact_id: String = query_scalar(
        "INSERT INTO fs.pol_derived_artifact
            (tenant, module_family, module_version, task_id, gate_epoch, dag_merkle_sha256, coverage_balanced, payload)
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
         RETURNING artifact_id::text",
    )
    .bind(scope.tenant_id())
    .bind(scope.module_family())
    .bind(module_version)
    .bind(scope.task_id())
    .bind(scope.gate_epoch())
    .bind(dag_merkle_sha256)
    .bind(coverage_balanced)
    .bind(payload)
    .fetch_one(&mut *db)
    .await?;

    for edge in lineage_edges {
        if let Some(ref rev) = edge.source_rev {
            sqlx::query(
                "INSERT INTO fs.pol_derived_lineage
                    (artifact_id, tenant, source_rev, prov_role, source_address, recorded_epoch)
                 VALUES ($1::uuid, $2, $3, $4, $5, $6)",
            )
            .bind(&artifact_id)
            .bind(scope.tenant_id())
            .bind(rev)
            .bind(&edge.role)
            .bind(&edge.address)
            .bind(scope.gate_epoch())
            .execute(&mut *db)
            .await?;
        }
    }
    for parent_id in parent_artifact_ids {
        sqlx::query(
            "INSERT INTO fs.pol_derived_lineage
                (artifact_id, tenant, parent_artifact_id, prov_role, source_address, recorded_epoch)
             VALUES ($1::uuid, $2, $3::uuid, 'reconciliation_input', '{}'::jsonb, $4)",
        )
        .bind(&artifact_id)
        .bind(scope.tenant_id())
        .bind(parent_id)
        .bind(scope.gate_epoch())
        .execute(&mut *db)
        .await?;
    }
    Ok(artifact_id)
}

/// Returns artifact IDs currently visible and valid through `fs.v_valid_artifacts`.
pub async fn query_valid_artifacts(db: &mut PgConnection) -> Result<Vec<String>> {
    let ids: Vec<String> =
        query_scalar("SELECT artifact_id::text FROM fs.v_valid_artifacts ORDER BY created_at")
            .fetch_all(db)
            .await?;
    Ok(ids)
}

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
