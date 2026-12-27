//! Output Proof & Coverage Gate (Barrier 4) for `DomainModule v2`.
//!
//! Verifies `narrowing_only`, `allow_corpus_scan == false`, exact Coverage Accounting
//! `A ⊔ I ⊔ G = S`, W3C PROV-DM DAG acyclicity + `dag_merkle_sha256`, exact decimal
//! strings, and subset binding against the verified `PgSessionScope`.

mod merkle;

pub use merkle::compute_dag_merkle_sha256;

use crate::extensions::biscuit::PgSessionScope;
use anyhow::{Result, ensure};
use merkle::{ensure_dag_acyclic, is_valid_decimal_str, verify_coverage_accounting};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use unidock_model::Error;

pub const VALID_PROV_ROLES: &[&str] = &[
    "primary_value",
    "header_context",
    "modifier",
    "tax_rule",
    "unit_scale",
    "arithmetic_evidence",
    "reconciliation_input",
];

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum DiscrepancyClass {
    None,
    SourceAuthorError,
    ExtractionUncertainty,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct DiscrepancyRecord {
    pub observed_decimal: Option<String>,
    pub recomputed_decimal: Option<String>,
    pub discrepancy_class: DiscrepancyClass,
    pub cell_state: String,
    pub address: Value,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct ProvEdge {
    pub source_id: String,
    pub target_id: String,
    pub role: String,
    pub address: Value,
    #[serde(default)]
    pub source_rev: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct ProvInvalidation {
    pub entity_id: String,
    pub reason: String,
    pub epoch: i64,
    #[serde(default)]
    pub source_rev: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct ProvDag {
    pub entities: Vec<Value>,
    pub activities: Vec<Value>,
    #[serde(rename = "wasDerivedFrom")]
    pub was_derived_from: Vec<ProvEdge>,
    #[serde(rename = "wasInvalidatedBy", default)]
    pub was_invalidated_by: Vec<ProvInvalidation>,
    pub dag_merkle_sha256: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(untagged)]
pub enum IgnoredInterval {
    Range {
        start_address: String,
        end_address: String,
        count: usize,
        reason: String,
    },
    Single {
        address: String,
        reason: String,
    },
}

impl IgnoredInterval {
    pub fn item_count(&self) -> usize {
        match self {
            Self::Range { count, .. } => *count,
            Self::Single { .. } => 1,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct CoverageAccounting {
    pub source_addresses_count: usize,
    pub accepted_count: usize,
    pub ignored_count: usize,
    pub gap_count: usize,
    pub missing_addresses: Vec<String>,
    pub duplicate_addresses: Vec<String>,
    pub foreign_addresses: Vec<String>,
    pub accepted_addresses: Vec<String>,
    pub explicitly_ignored: Vec<IgnoredInterval>,
    pub gap_addresses: Vec<String>,
    pub balanced: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct DomainModuleV2Output {
    pub contract_version: String,
    pub tenant_id: String,
    pub gate_epoch: i64,
    pub allow_corpus_scan: bool,
    pub max_input_scope: String,
    pub narrowing_only: bool,
    pub provenance_dag: ProvDag,
    pub coverage_accounting: CoverageAccounting,
    #[serde(default)]
    pub discrepancies: Vec<DiscrepancyRecord>,
}

pub struct ProofAndCoverageGate;

impl ProofAndCoverageGate {
    /// Fail-closed validation of a `DomainModule v2` output against a verified Biscuit session scope.
    pub fn verify(output: &DomainModuleV2Output, scope: &PgSessionScope) -> Result<()> {
        ensure!(
            output.contract_version == "domain-module/2",
            Error::BadSchema
        );
        ensure!(output.narrowing_only, Error::Denied);
        ensure!(!output.allow_corpus_scan, Error::Denied);
        ensure!(
            output.max_input_scope == "explicit_rev_list_only",
            Error::Denied
        );
        ensure!(output.tenant_id == scope.tenant_id(), Error::Denied);
        ensure!(output.gate_epoch == scope.gate_epoch(), Error::Denied);

        verify_coverage_accounting(&output.coverage_accounting)?;

        ensure_dag_acyclic(&output.provenance_dag.was_derived_from)?;
        let expected_merkle = compute_dag_merkle_sha256(&output.provenance_dag.was_derived_from);
        ensure!(
            output.provenance_dag.dag_merkle_sha256 == expected_merkle,
            Error::BadSchema
        );
        ensure!(
            !output.provenance_dag.was_derived_from.is_empty(),
            Error::Denied
        );
        for edge in &output.provenance_dag.was_derived_from {
            let rev = edge.source_rev.as_deref().unwrap_or("");
            ensure!(
                !rev.is_empty() && scope.allowed_revs().contains(rev),
                Error::Denied
            );
        }
        ensure!(
            output.provenance_dag.was_invalidated_by.is_empty(),
            Error::Denied
        );

        for d in &output.discrepancies {
            if let Some(ref v) = d.observed_decimal {
                ensure!(is_valid_decimal_str(v), Error::BadSchema);
            }
            if let Some(ref v) = d.recomputed_decimal {
                ensure!(is_valid_decimal_str(v), Error::BadSchema);
            }
            ensure!(
                matches!(
                    d.cell_state.as_str(),
                    "present" | "zero" | "empty" | "absent" | "gap"
                ),
                Error::BadSchema
            );
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::extensions::biscuit::{BiscuitAuthorityClaims, BiscuitAuthorizer, BiscuitKeyPair};
    use serde_json::json;
    use std::collections::BTreeSet;

    fn sample_scope() -> PgSessionScope {
        let kp = BiscuitKeyPair::generate().unwrap();
        let now = 1_700_000_000;
        let tok = kp
            .mint(&BiscuitAuthorityClaims {
                tenant_id: "t1".into(),
                task_id: "task_1".into(),
                module_family: "sample_domain".into(),
                gate_epoch: 3,
                allowed_revs: BTreeSet::from(["rev_a".into()]),
                rights: BTreeSet::from(["analyze".into()]),
                issued_at: now,
                expires_at: now + 120,
            })
            .unwrap()
            .seal_readonly()
            .unwrap();
        BiscuitAuthorizer::authorize(
            &tok,
            &kp.public_key_bytes(),
            "t1",
            "task_1",
            3,
            "analyze",
            now + 10,
        )
        .unwrap()
    }

    fn sample_output(rev: &str) -> DomainModuleV2Output {
        let edges = vec![ProvEdge {
            source_id: "blk_1".into(),
            target_id: "ent_1".into(),
            role: "primary_value".into(),
            address: json!({"part": "p1", "ref": "r1"}),
            source_rev: Some(rev.into()),
        }];
        let merkle = compute_dag_merkle_sha256(&edges);
        DomainModuleV2Output {
            contract_version: "domain-module/2".into(),
            tenant_id: "t1".into(),
            gate_epoch: 3,
            allow_corpus_scan: false,
            max_input_scope: "explicit_rev_list_only".into(),
            narrowing_only: true,
            provenance_dag: ProvDag {
                entities: vec![json!({"id": "ent_1"})],
                activities: vec![json!({"id": "act_1", "gate_epoch": 3})],
                was_derived_from: edges,
                was_invalidated_by: vec![],
                dag_merkle_sha256: merkle,
            },
            coverage_accounting: CoverageAccounting {
                source_addresses_count: 5,
                accepted_count: 1,
                ignored_count: 3,
                gap_count: 1,
                missing_addresses: vec![],
                duplicate_addresses: vec![],
                foreign_addresses: vec![],
                accepted_addresses: vec!["p1:r1".into()],
                explicitly_ignored: vec![IgnoredInterval::Range {
                    start_address: "p1:r2".into(),
                    end_address: "p1:r4".into(),
                    count: 3,
                    reason: "layout_noise".into(),
                }],
                gap_addresses: vec!["p1:r5".into()],
                balanced: true,
            },
            discrepancies: vec![DiscrepancyRecord {
                observed_decimal: Some("100.00".into()),
                recomputed_decimal: Some("100.00".into()),
                discrepancy_class: DiscrepancyClass::None,
                cell_state: "present".into(),
                address: json!({"part": "p1", "ref": "r1"}),
            }],
        }
    }

    #[test]
    fn gate_accepts_valid_output_and_rejects_violations() {
        let scope = sample_scope();
        let valid = sample_output("rev_a");
        assert!(ProofAndCoverageGate::verify(&valid, &scope).is_ok());

        let foreign_rev = sample_output("rev_b");
        assert!(ProofAndCoverageGate::verify(&foreign_rev, &scope).is_err());

        let mut cycle = sample_output("rev_a");
        cycle.provenance_dag.was_derived_from.push(ProvEdge {
            source_id: "ent_1".into(),
            target_id: "blk_1".into(),
            role: "modifier".into(),
            address: json!({"part": "p1", "ref": "r1"}),
            source_rev: Some("rev_a".into()),
        });
        cycle.provenance_dag.dag_merkle_sha256 =
            compute_dag_merkle_sha256(&cycle.provenance_dag.was_derived_from);
        assert!(ProofAndCoverageGate::verify(&cycle, &scope).is_err());

        let mut bad_cov = sample_output("rev_a");
        bad_cov.coverage_accounting.ignored_count = 2;
        assert!(ProofAndCoverageGate::verify(&bad_cov, &scope).is_err());

        let mut bad_merkle = sample_output("rev_a");
        bad_merkle.provenance_dag.dag_merkle_sha256 = "0".repeat(64);
        assert!(ProofAndCoverageGate::verify(&bad_merkle, &scope).is_err());
    }

    #[test]
    fn gate_rejects_overflow_duplicate_ignored_and_merkle_odd_leaf_duplication() {
        let scope = sample_scope();

        let mut overflow = sample_output("rev_a");
        overflow.coverage_accounting.explicitly_ignored = vec![
            IgnoredInterval::Range {
                start_address: "p1:r2".into(),
                end_address: "p1:r3".into(),
                count: usize::MAX,
                reason: "noise".into(),
            },
            IgnoredInterval::Single {
                address: "p1:r4".into(),
                reason: "noise".into(),
            },
        ];
        overflow.coverage_accounting.ignored_count = 0;
        overflow.coverage_accounting.source_addresses_count = 2;
        assert!(ProofAndCoverageGate::verify(&overflow, &scope).is_err());

        let mut dup_ignored = sample_output("rev_a");
        dup_ignored.coverage_accounting.explicitly_ignored = vec![IgnoredInterval::Single {
            address: "p1:r1".into(),
            reason: "dup".into(),
        }];
        dup_ignored.coverage_accounting.ignored_count = 1;
        dup_ignored.coverage_accounting.source_addresses_count = 3;
        assert!(ProofAndCoverageGate::verify(&dup_ignored, &scope).is_err());

        let mut dup_pair = sample_output("rev_a");
        dup_pair.coverage_accounting.explicitly_ignored = vec![
            IgnoredInterval::Single {
                address: "p1:r2".into(),
                reason: "dup1".into(),
            },
            IgnoredInterval::Single {
                address: "p1:r2".into(),
                reason: "dup2".into(),
            },
        ];
        dup_pair.coverage_accounting.ignored_count = 2;
        dup_pair.coverage_accounting.source_addresses_count = 4;
        assert!(ProofAndCoverageGate::verify(&dup_pair, &scope).is_err());

        let edge = |id: &str| ProvEdge {
            source_id: format!("src_{id}"),
            target_id: format!("tgt_{id}"),
            role: "primary_value".into(),
            address: json!({"part": "p1", "ref": id}),
            source_rev: Some("rev_a".into()),
        };
        let a = edge("a");
        let b = edge("b");
        let c = edge("c");
        let m3 = compute_dag_merkle_sha256(&[a.clone(), b.clone(), c.clone()]);
        let m4 = compute_dag_merkle_sha256(&[a, b, c.clone(), c]);
        assert_ne!(m3, m4);
    }

    #[test]
    fn merkle_golden_vectors_match_python_sdk() {
        let edges: Vec<ProvEdge> = (0..5)
            .map(|i| ProvEdge {
                source_id: format!("src_{i}"),
                target_id: format!("tgt_{i}"),
                role: "primary_value".into(),
                address: json!({"part": "p1", "ref": format!("r{i}")}),
                source_rev: Some("rev_a".into()),
            })
            .collect();
        let expected = [
            "a6c79a096c55326c7c4b9d3abc1e1144efff57720829650df867a1040ca1414d",
            "e3edc95e9b3a126fe011ca80a8125ec5a4dd630fba2c110f1ce5bb590a6210ba",
            "1e3bca3785ddc458b0b4cf0526dfa0257a2f61b67e931170991ecb40a7ca234d",
            "81ee40fe5616b0161e47777538434f9b0dad3e0f7dd95cfd961a0de141bd8891",
            "0eacf333e516cd87b392e99ae55d1de5687fc3d8024e63d4cb80e9da40d120e8",
            "093d41115ba0be75e6c87b8d902201b253566364821f019e59aab9979b030e2c",
        ];
        for (n, want) in expected.iter().enumerate() {
            assert_eq!(compute_dag_merkle_sha256(&edges[..n]), *want, "n={n}");
        }
        let dup3 = compute_dag_merkle_sha256(&[
            edges[0].clone(),
            edges[1].clone(),
            edges[2].clone(),
            edges[2].clone(),
        ]);
        assert_eq!(
            dup3,
            "ec5c6e68f2b6c0535b1f4c01d53ece6527dda5914dc8fb3ad9bee0d123d3e97a"
        );
        assert_ne!(dup3, expected[3]);
    }
}
