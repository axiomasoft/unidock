//! PROV-DM DAG Merkle root computation, acyclicity validation, and coverage partition checks.

use super::{CoverageAccounting, IgnoredInterval, ProvEdge, VALID_PROV_ROLES};
use anyhow::{Result, ensure};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet, VecDeque};
use unidock_model::Error;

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

pub(super) fn is_valid_decimal_str(s: &str) -> bool {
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

pub(super) fn ensure_dag_acyclic(edges: &[ProvEdge]) -> Result<()> {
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

pub(super) fn verify_coverage_accounting(cov: &CoverageAccounting) -> Result<()> {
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
