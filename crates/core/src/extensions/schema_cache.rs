//! Content-addressed schema induction cache keyed by `(module_id, schema_version, k_schema)`.
//!
//! Strictly excludes `address/1` and numeric literals from `k_schema`, enforces `max_retries=0`,
//! and refuses caching entries until deterministic `Decimal` validation succeeds.

use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use unidock_model::Error;

pub const SCHEMA_INDUCTION_MAX_RETRIES: u8 = 0;

#[derive(Debug, Clone, Hash, PartialEq, Eq, Serialize, Deserialize)]
pub struct SchemaCacheKey {
    pub module_id: String,
    pub schema_version: String,
    pub k_schema: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct SchemaCacheEntry {
    pub key: SchemaCacheKey,
    pub mapping: Value,
    pub decimal_validated: bool,
    pub gate_epoch: i64,
    pub max_retries: u8,
}

/// Computes canonical SHA-256 `k_schema` from structural header labels and column type tags.
/// Callers must pass delexicalized structural labels without `address/1` or numeric values.
pub fn compute_k_schema(header_paths: &[String], col_types: &[String]) -> String {
    let mut h = Sha256::new();
    h.update(b"k-schema/2");
    for path in header_paths {
        let norm: String = path
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
            .to_lowercase();
        h.update(b"\x1e");
        h.update(norm.as_bytes());
    }
    h.update(b"\x1d");
    for ct in col_types {
        h.update(b"\x1e");
        h.update(ct.trim().to_ascii_lowercase().as_bytes());
    }
    hex::encode(h.finalize())
}

#[derive(Default)]
pub struct SchemaCache {
    entries: HashMap<SchemaCacheKey, SchemaCacheEntry>,
}

impl SchemaCache {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn get(&self, key: &SchemaCacheKey) -> Option<&SchemaCacheEntry> {
        self.entries.get(key)
    }

    pub fn insert(&mut self, entry: SchemaCacheEntry) -> Result<()> {
        ensure!(entry.decimal_validated, Error::Denied);
        ensure!(
            entry.max_retries == SCHEMA_INDUCTION_MAX_RETRIES,
            Error::BadSchema
        );
        ensure!(entry.gate_epoch >= 1, Error::BadSchema);
        ensure!(entry.key.k_schema.len() == 64, Error::BadSchema);
        ensure!(entry.mapping.is_object(), Error::BadSchema);
        self.entries.insert(entry.key.clone(), entry);
        Ok(())
    }

    pub fn invalidate_before_epoch(&mut self, min_epoch: i64) -> usize {
        let before = self.entries.len();
        self.entries.retain(|_, v| v.gate_epoch >= min_epoch);
        before - self.entries.len()
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn schema_cache_requires_decimal_validation_and_zero_retries() {
        let k = compute_k_schema(
            &["idx".into(), "title".into(), "amount".into()],
            &["index".into(), "text".into(), "numeric".into()],
        );
        let key = SchemaCacheKey {
            module_id: "mod_a".into(),
            schema_version: "2".into(),
            k_schema: k.clone(),
        };
        let mut cache = SchemaCache::new();
        assert!(
            cache
                .insert(SchemaCacheEntry {
                    key: key.clone(),
                    mapping: json!({"0": "pos"}),
                    decimal_validated: false,
                    gate_epoch: 1,
                    max_retries: 0,
                })
                .is_err()
        );
        assert!(
            cache
                .insert(SchemaCacheEntry {
                    key: key.clone(),
                    mapping: json!({"0": "pos"}),
                    decimal_validated: true,
                    gate_epoch: 1,
                    max_retries: 1,
                })
                .is_err()
        );
        cache
            .insert(SchemaCacheEntry {
                key: key.clone(),
                mapping: json!({"0": "pos"}),
                decimal_validated: true,
                gate_epoch: 2,
                max_retries: 0,
            })
            .unwrap();
        assert_eq!(cache.get(&key).unwrap().mapping, json!({"0": "pos"}));
        assert_eq!(cache.invalidate_before_epoch(3), 1);
        assert!(cache.is_empty());
    }
}
