//! Output Proof & Coverage Gate (Barrier 4) for `DomainModule v2`.
//!
//! Verifies `narrowing_only`, `allow_corpus_scan == false`, exact Coverage Accounting
//! `A ⊔ I ⊔ G = S`, W3C PROV-DM DAG acyclicity + `dag_merkle_sha256`, exact decimal
//! strings, and subset binding against the verified `PgSessionScope`.

use crate::extensions::biscuit::PgSessionScope;
use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet, VecDeque};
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

/// Computes canonical SHA-256 Merkle root over sorted PROV-DM `wasDerivedFrom` edges.
/// Promotes unpaired odd nodes without duplication and binds the leaf count in the root tag
/// to eliminate odd-leaf second-preimage collisions (`[A, B, C] != [A, B, C, C]`).
pub fn compute_dag_merkle_sha256(edges: &[ProvEdge]) -> String {
    let mut leaves: Vec<String> = edges
        .iter()
        .map(|e| {
            let mut h = Sha256::new();
            h.update(b"prov-edge/1");
            h.update(e.source_id.as_bytes());
            h.update(b"\0");
            h.update(e.target_id.as_bytes());
            h.update(b"\0");
            h.update(e.role.as_bytes());
            h.update(b"\0");
            h.update(e.source_rev.as_deref().unwrap_or("").as_bytes());
            h.update(b"\0");
            h.update(e.address.to_string().as_bytes());
            hex::encode(h.finalize())
        })
        .collect();
    leaves.sort();
    if leaves.is_empty() {
        return hex::encode(Sha256::digest(b"prov-dag-empty/1"));
    }
    let leaf_count = leaves.len() as u64;
    let mut layer = leaves;
    while layer.len() > 1 {
        let mut next = Vec::with_capacity(layer.len().div_ceil(2));
        for pair in layer.chunks(2) {
            if pair.len() == 2 {
                let mut h = Sha256::new();
                h.update(b"prov-node/1");
                h.update(pair[0].as_bytes());
                h.update(b":");
                h.update(pair[1].as_bytes());
                next.push(hex::encode(h.finalize()));
            } else {
                // Promote unpaired odd node without duplication.
                next.push(pair[0].clone());
            }
        }
        layer = next;
    }
    let top = layer.pop().unwrap_or_default();
    let mut root = Sha256::new();
    root.update(b"prov-root/1");
    root.update(leaf_count.to_be_bytes());
    root.update(top.as_bytes());
    hex::encode(root.finalize())
}

fn is_valid_decimal_str(s: &str) -> bool {
    if s.is_empty() {
        return false;
    }
    let body = s.strip_prefix('-').unwrap_or(s);
    if body.is_empty() {
        return false;
    }
    let mut parts = body.split('.');
    match (parts.next(), parts.next(), parts.next()) {
        (Some(int_p), None, None) => !int_p.is_empty() && int_p.bytes().all(|b| b.is_ascii_digit()),
        (Some(int_p), Some(frac_p), None) => {
            !int_p.is_empty()
                && !frac_p.is_empty()
                && int_p.bytes().all(|b| b.is_ascii_digit())
                && frac_p.bytes().all(|b| b.is_ascii_digit())
        }
        _ => false,
    }
}

fn ensure_dag_acyclic(edges: &[ProvEdge]) -> Result<()> {
    let mut adj: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
    let mut indeg: BTreeMap<&str, usize> = BTreeMap::new();
    for e in edges {
        ensure!(
            VALID_PROV_ROLES.contains(&e.role.as_str()),
            Error::BadSchema
        );
        ensure!(
            !e.source_id.is_empty() && !e.target_id.is_empty(),
            Error::BadSchema
        );
        ensure!(e.source_id != e.target_id, Error::BadSchema);
        indeg.entry(e.source_id.as_str()).or_insert(0);
        *indeg.entry(e.target_id.as_str()).or_insert(0) += 1;
        adj.entry(e.source_id.as_str())
            .or_default()
            .push(e.target_id.as_str());
    }
    let mut q: VecDeque<&str> = indeg
        .iter()
        .filter(|(_, d)| **d == 0)
        .map(|(n, _)| *n)
        .collect();
    let mut visited = 0usize;
    while let Some(node) = q.pop_front() {
        visited += 1;
        if let Some(nexts) = adj.get(node) {
            for &nxt in nexts {
                if let Some(d) = indeg.get_mut(nxt) {
                    *d -= 1;
                    if *d == 0 {
                        q.push_back(nxt);
                    }
                }
            }
        }
    }
    ensure!(visited == indeg.len(), Error::BadSchema);
    Ok(())
}

fn verify_coverage_accounting(cov: &CoverageAccounting) -> Result<()> {
    ensure!(cov.balanced, Error::BadSchema);
    ensure!(cov.missing_addresses.is_empty(), Error::BadSchema);
    ensure!(cov.duplicate_addresses.is_empty(), Error::BadSchema);
    ensure!(cov.foreign_addresses.is_empty(), Error::Denied);
    ensure!(
        cov.accepted_addresses.len() == cov.accepted_count,
        Error::BadSchema
    );
    ensure!(cov.gap_addresses.len() == cov.gap_count, Error::BadSchema);

    let mut ignored_sum = 0usize;
    for interval in &cov.explicitly_ignored {
        ignored_sum = ignored_sum
            .checked_add(interval.item_count())
            .ok_or_else(|| anyhow::anyhow!(Error::BadSchema))?;
    }
    ensure!(ignored_sum == cov.ignored_count, Error::BadSchema);

    let total = cov
        .accepted_count
        .checked_add(cov.ignored_count)
        .and_then(|s| s.checked_add(cov.gap_count))
        .ok_or_else(|| anyhow::anyhow!(Error::BadSchema))?;
    ensure!(total == cov.source_addresses_count, Error::BadSchema);

    let mut seen = BTreeSet::new();
    for addr in cov
        .accepted_addresses
        .iter()
        .chain(cov.gap_addresses.iter())
    {
        ensure!(
            !addr.is_empty() && seen.insert(addr.as_str()),
            Error::BadSchema
        );
    }
    for interval in &cov.explicitly_ignored {
        match interval {
            IgnoredInterval::Single { address, reason } => {
                ensure!(
                    !address.is_empty() && !reason.is_empty() && seen.insert(address.as_str()),
                    Error::BadSchema
                );
            }
            IgnoredInterval::Range {
                start_address,
                end_address,
                count,
                reason,
            } => {
                ensure!(
                    *count >= 1
                        && !start_address.is_empty()
                        && !end_address.is_empty()
                        && !reason.is_empty(),
                    Error::BadSchema
                );
                if *count == 1 {
                    ensure!(
                        start_address == end_address && seen.insert(start_address.as_str()),
                        Error::BadSchema
                    );
                } else {
                    ensure!(
                        start_address != end_address
                            && seen.insert(start_address.as_str())
                            && seen.insert(end_address.as_str()),
                        Error::BadSchema
                    );
                }
            }
        }
    }
    Ok(())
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

        // Coverage partition check: A ⊔ I ⊔ G = S.
        verify_coverage_accounting(&output.coverage_accounting)?;

        // PROV-DM DAG acyclicity, role validity, Merkle root, and allowed_revs subset check.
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

        // Exact decimal check on discrepancies.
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

        // Foreign rev rejected.
        let foreign_rev = sample_output("rev_b");
        assert!(ProofAndCoverageGate::verify(&foreign_rev, &scope).is_err());

        // Cycle rejected.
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

        // Unbalanced coverage rejected.
        let mut bad_cov = sample_output("rev_a");
        bad_cov.coverage_accounting.ignored_count = 2;
        assert!(ProofAndCoverageGate::verify(&bad_cov, &scope).is_err());

        // Merkle mismatch rejected.
        let mut bad_merkle = sample_output("rev_a");
        bad_merkle.provenance_dag.dag_merkle_sha256 = "0".repeat(64);
        assert!(ProofAndCoverageGate::verify(&bad_merkle, &scope).is_err());
    }

    #[test]
    fn gate_rejects_overflow_duplicate_ignored_and_merkle_odd_leaf_duplication() {
        let scope = sample_scope();

        // Ignored interval sum overflow fails cleanly instead of wrapping/panicking.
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

        // Duplicate ignored address or overlap with accepted address rejected.
        let mut dup_ignored = sample_output("rev_a");
        dup_ignored.coverage_accounting.explicitly_ignored = vec![IgnoredInterval::Single {
            address: "p1:r1".into(), // overlaps accepted_addresses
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

        // Merkle second-preimage regression: [A, B, C] != [A, B, C, C].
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
}
