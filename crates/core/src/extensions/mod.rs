//! Pure D12 extension descriptor, digest, narrowing evaluation, and DomainModule v2
//! isolation barriers (Ed25519 Biscuit attenuation, Proof & Coverage Gate, `K_schema` cache,
//! and isolated worker runner profiles).
use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use unidock_model::{Error, digest, id};

pub mod biscuit;
pub mod gate;
pub mod runner;
pub mod schema_cache;

pub use biscuit::{
    AttenuationBlock, AttenuationCheck, BiscuitAuthorityClaims, BiscuitAuthorizer, BiscuitKeyPair,
    BiscuitToken, MAX_ATTENUATION_BLOCKS, MAX_BISCUIT_TTL_SECS, MAX_WIRE_BYTES,
    MIN_BISCUIT_TTL_SECS, PgSessionScope, redact_biscuit_tokens,
};
pub use gate::{
    CoverageAccounting, DiscrepancyClass, DiscrepancyRecord, DomainModuleV2Output, IgnoredInterval,
    ProofAndCoverageGate, ProvDag, ProvEdge, ProvInvalidation, compute_dag_merkle_sha256,
};
pub use runner::{
    MAX_WORKER_RSS_BYTES, MIN_LANDLOCK_ABI, MIN_WASMTIME_VERSION, WorkerIsolationProfile,
};
pub use schema_cache::{SchemaCache, SchemaCacheEntry, SchemaCacheKey, compute_k_schema};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ExtensionSpec {
    pub family: String,
    pub version: String,
    /// Must be one of `rust_handler`, `local_ipc`, `domain_module`.
    pub kind: String,
    pub rules_version: String,
    pub result_schema: String,
    pub manifest: Value,
}

impl ExtensionSpec {
    pub fn validate(&self, actor: &str) -> Result<()> {
        ensure!(
            id(&self.family)
                && id(&self.version)
                && id(&self.rules_version)
                && id(&self.result_schema)
                && id(actor)
                && matches!(
                    self.kind.as_str(),
                    "rust_handler" | "local_ipc" | "domain_module"
                )
                && self.manifest.is_object(),
            Error::BadSchema
        );
        Ok(())
    }

    pub fn digest(&self) -> Vec<u8> {
        digest(&json!([
            "d12-ext/1",
            self.family,
            self.version,
            self.kind,
            self.rules_version,
            self.result_schema,
            self.manifest
        ]))
    }
}

/// Fail-closed D12 narrowing rule: an extension can only restrict access.
/// Any `Err`, conflict, or `false` closes the action.
pub fn evaluate_narrowing(base_allowed: bool, extension_decisions: &[Result<bool>]) -> bool {
    if !base_allowed {
        return false;
    }
    extension_decisions
        .iter()
        .all(|decision| matches!(decision, Ok(true)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn narrowing_only_fails_closed_on_deny_or_conflict() {
        assert!(evaluate_narrowing(true, &[]));
        assert!(evaluate_narrowing(true, &[Ok(true), Ok(true)]));
        assert!(!evaluate_narrowing(true, &[Ok(true), Ok(false)]));
        assert!(!evaluate_narrowing(
            true,
            &[Ok(true), Err(anyhow::anyhow!("conflict"))]
        ));
        assert!(!evaluate_narrowing(false, &[Ok(true)]));
    }

    #[test]
    fn validates_extension_spec() {
        let spec = ExtensionSpec {
            family: "sample_domain".into(),
            version: "1".into(),
            kind: "domain_module".into(),
            rules_version: "rules_v1".into(),
            result_schema: "sample_result_v1".into(),
            manifest: json!({"narrowing_only": true}),
        };
        assert!(spec.validate("operator").is_ok());
        assert_eq!(spec.digest().len(), 32);
        let mut bad = spec.clone();
        bad.kind = "remote_untrusted".into();
        assert_eq!(
            Error::from_anyhow(&bad.validate("operator").unwrap_err()),
            Some(Error::BadSchema)
        );
    }
}
