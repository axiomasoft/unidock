//! Reusable, idempotent, domain-neutral seed helpers kept strictly separate from DDL migrations.
use crate::extensions::{ExtensionSpec, register_extension};
use crate::*;

/// Idempotently seeds the baseline policy version record (admin connection).
pub async fn seed_policy_version(
    db: &mut PgConnection,
    config: &Value,
    actor: &str,
) -> Result<Vec<u8>> {
    ensure!(config.is_object() && id(actor), Error::BadSchema);
    let sha = digest(config);
    query(
        "INSERT INTO pol_version(spec,config_sha,hook_sha,manifest,activated_by)
         VALUES($1,$1,NULL,$2,$3) ON CONFLICT (spec) DO NOTHING",
    )
    .bind(&sha)
    .bind(config)
    .bind(actor)
    .execute(db)
    .await?;
    Ok(sha)
}

/// Idempotently registers caller-supplied D12 extensions under `epoch`.
pub async fn seed_extensions(
    db: &mut PgConnection,
    epoch: i64,
    specs: &[ExtensionSpec],
    actor: &str,
) -> Result<Vec<Vec<u8>>> {
    let mut digests = Vec::with_capacity(specs.len());
    for spec in specs {
        digests.push(register_extension(db, epoch, spec, actor).await?);
    }
    Ok(digests)
}

/// Idempotently records a per-tenant blob entry without leaking cross-tenant metadata.
pub async fn seed_tenant_blob(
    db: &mut PgConnection,
    tenant: &str,
    sha: &[u8],
    bytes: i64,
) -> Result<()> {
    ensure!(
        id(tenant) && sha.len() == 32 && bytes >= 0,
        Error::BadSchema
    );
    query(
        "INSERT INTO lib_tenant_blob(tenant,sha,bytes,blocked)
         VALUES($1,$2,$3,false) ON CONFLICT (tenant,sha) DO NOTHING",
    )
    .bind(tenant)
    .bind(sha)
    .bind(bytes)
    .execute(db)
    .await?;
    Ok(())
}
