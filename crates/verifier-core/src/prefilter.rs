//! Level 0 structural balance prefilter (M1-M7) over exact rationals.

use std::collections::HashMap;

use serde_json::Value;

use crate::graph::{FactorKind, MathFactor, MathGraph, MathNode, NodeState, PrefilterAnomaly};
use crate::rational::ExactRat;
use crate::rounding::{policy_a_tolerance, preimage, round_exact};

fn factor_delta(
    factor: &MathFactor,
    nodes_by_id: &HashMap<&str, &MathNode>,
    default_scale: u64,
) -> Option<ExactRat> {
    let out_node = nodes_by_id.get(factor.output.as_str())?;
    let out_val = ExactRat::parse_decimal(out_node.observed_value.as_deref()?).ok()?;
    match factor.kind {
        FactorKind::Sum => {
            let mut acc = ExactRat::zero();
            for (i, id) in factor.inputs.iter().enumerate() {
                let n = nodes_by_id.get(id.as_str())?;
                if n.state == NodeState::Empty {
                    continue;
                }
                let raw = n.observed_value.as_deref()?;
                let v = ExactRat::parse_decimal(raw).ok()?;
                let sign = factor.signs.get(i).copied().unwrap_or(1);
                if sign < 0 {
                    acc = &acc - &v;
                } else {
                    acc = &acc + &v;
                }
            }
            Some(&out_val - &acc)
        }
        FactorKind::ProdRound | FactorKind::DualProdRound => {
            let mut acc = ExactRat::one();
            for id in &factor.inputs {
                let n = nodes_by_id.get(id.as_str())?;
                let v = ExactRat::parse_decimal(n.observed_value.as_deref()?).ok()?;
                acc = &acc * &v;
            }
            for cf in &factor.const_factors {
                let v = ExactRat::parse_decimal(cf).ok()?;
                acc = &acc * &v;
            }
            let addon = if let Some(aid) = &factor.addon_node {
                let an = nodes_by_id.get(aid.as_str())?;
                ExactRat::parse_decimal(an.observed_value.as_deref()?).ok()?
            } else {
                ExactRat::zero()
            };
            let exp = &round_exact(&acc, factor.decimals, factor.rounding_mode) + &addon;
            let _ = default_scale;
            Some(&out_val - &exp)
        }
        _ => None,
    }
}

fn find_duplicate_subtotals(subtotals: &[(String, ExactRat)], target: &ExactRat) -> Vec<String> {
    let n = subtotals.len().min(20);
    // Depth 1..=4 bounded subset-sum (exact rational equality).
    for (id, val) in subtotals.iter().take(n) {
        if val == target {
            return vec![id.clone()];
        }
    }
    for i in 0..n {
        for j in (i + 1)..n {
            if &(&subtotals[i].1 + &subtotals[j].1) == target {
                return vec![subtotals[i].0.clone(), subtotals[j].0.clone()];
            }
        }
    }
    for i in 0..n {
        for j in (i + 1)..n {
            let s2 = &subtotals[i].1 + &subtotals[j].1;
            for k in (j + 1)..n {
                if &(&s2 + &subtotals[k].1) == target {
                    return vec![
                        subtotals[i].0.clone(),
                        subtotals[j].0.clone(),
                        subtotals[k].0.clone(),
                    ];
                }
            }
        }
    }
    for i in 0..n {
        for j in (i + 1)..n {
            let s2 = &subtotals[i].1 + &subtotals[j].1;
            for k in (j + 1)..n {
                let s3 = &s2 + &subtotals[k].1;
                for m in (k + 1)..n {
                    if &(&s3 + &subtotals[m].1) == target {
                        return vec![
                            subtotals[i].0.clone(),
                            subtotals[j].0.clone(),
                            subtotals[k].0.clone(),
                            subtotals[m].0.clone(),
                        ];
                    }
                }
            }
        }
    }
    Vec::new()
}

fn addresses_for(
    nodes_by_id: &HashMap<&str, &MathNode>,
    node_ids: &[String],
    fallback: &[Value],
) -> Vec<Value> {
    let mut out = Vec::new();
    for id in node_ids {
        if let Some(n) = nodes_by_id.get(id.as_str()) {
            out.push(n.address.clone());
        }
    }
    if out.is_empty() {
        out.extend(fallback.iter().cloned());
    }
    out
}

/// Run Level 0 structural anomaly prefilters (M1-M7) over a `MathGraph` in exact `Q`.
pub fn run_prefilter(graph: &MathGraph) -> Vec<PrefilterAnomaly> {
    let nodes_by_id: HashMap<&str, &MathNode> = graph
        .nodes
        .iter()
        .map(|n| (n.node_id.as_str(), n))
        .collect();
    let mut anomalies = Vec::new();

    // M1a: ordinal sequence gap detection.
    for grp in &graph.sequence_groups {
        if grp.ordinals.len() >= 2 {
            let mut sorted = grp.ordinals.clone();
            sorted.sort_unstable();
            let missing: Vec<i64> = sorted
                .windows(2)
                .flat_map(|w| ((w[0] + 1)..w[1]).collect::<Vec<_>>())
                .collect();
            if !missing.is_empty() {
                let mut nids = Vec::new();
                if let Some(tn) = &grp.total_node {
                    nids.push(tn.clone());
                }
                let addrs = addresses_for(&nodes_by_id, &nids, &[]);
                anomalies.push(PrefilterAnomaly {
                    code: "ordinal_gap_detected".to_string(),
                    kind: "M1".to_string(),
                    factor_ids: Vec::new(),
                    node_ids: nids,
                    addresses: addrs,
                    delta: None,
                    detail: format!(
                        "sequence group '{}' missing ordinals: {:?}",
                        grp.group_id, missing
                    ),
                });
            }
        }
    }

    let subtotals: Vec<(String, ExactRat)> = graph
        .page_subtotals
        .iter()
        .filter_map(|ps| {
            ExactRat::parse_decimal(&ps.value)
                .ok()
                .map(|v| (ps.node_id.clone(), v))
        })
        .collect();

    let mut failing_prod_deltas: Vec<(&MathFactor, ExactRat)> = Vec::new();
    let mut sum_factors: Vec<(&MathFactor, ExactRat)> = Vec::new();

    for factor in &graph.factors {
        let Some(delta) = factor_delta(factor, &nodes_by_id, graph.scale_unit) else {
            continue;
        };
        let scale_unit = factor.scale_unit.unwrap_or(graph.scale_unit);
        let tol = policy_a_tolerance(factor.decimals, scale_unit);
        let abs_delta = delta.abs();

        if matches!(
            factor.kind,
            FactorKind::ProdRound | FactorKind::DualProdRound
        ) && abs_delta > tol
        {
            failing_prod_deltas.push((factor, delta.clone()));
            continue;
        }
        if factor.kind != FactorKind::Sum {
            continue;
        }
        sum_factors.push((factor, delta.clone()));
        if abs_delta <= tol {
            continue;
        }

        let Some(out_node) = nodes_by_id.get(factor.output.as_str()) else {
            continue;
        };
        let Ok(out_val) = out_node
            .observed_value
            .as_deref()
            .ok_or(())
            .and_then(|s| ExactRat::parse_decimal(s).map_err(|_| ()))
        else {
            continue;
        };
        let expected_sum = &out_val - &delta;

        // M1b: exact mod-9 digit transposition check on |delta * 10^d|.
        let scaled_delta = &abs_delta * &ExactRat::pow10_rat(factor.decimals);
        if scaled_delta.is_integer() && !scaled_delta.is_zero() {
            let big = scaled_delta.floor_big();
            let nine = num_bigint::BigInt::from(9_u8);
            if (&big % &nine) == num_bigint::BigInt::from(0_u8) {
                anomalies.push(PrefilterAnomaly {
                    code: "transposition_mod9_suspected".to_string(),
                    kind: "M1".to_string(),
                    factor_ids: vec![factor.factor_id.clone()],
                    node_ids: vec![factor.output.clone()],
                    addresses: factor.addresses.clone(),
                    delta: Some(delta.to_decimal_string(factor.decimals)),
                    detail: format!(
                        "residual {} is divisible by 9 in least significant digits",
                        delta.to_decimal_string(factor.decimals)
                    ),
                });
            }
        }

        // M2: duplicate page subtotal via exact bounded subset-sum.
        // Declared total exceeds item sum (delta > 0) when a page subtotal is double-counted.
        if !subtotals.is_empty() && delta.is_positive() {
            let matched = find_duplicate_subtotals(&subtotals, &abs_delta);
            if !matched.is_empty() {
                let mut nids = matched.clone();
                nids.push(factor.output.clone());
                let addrs = addresses_for(&nodes_by_id, &nids, &factor.addresses);
                anomalies.push(PrefilterAnomaly {
                    code: "duplicate_subtotal_suspected".to_string(),
                    kind: "M2".to_string(),
                    factor_ids: vec![factor.factor_id.clone()],
                    node_ids: nids,
                    addresses: addrs,
                    delta: Some(delta.to_decimal_string(factor.decimals)),
                    detail: format!("residual matches page subtotal(s): {:?}", matched),
                });
            }
        }

        // M3: hidden ratio / global coefficient lattice match against ratio_catalog.
        if !expected_sum.is_zero() && !graph.ratio_catalog.is_empty() {
            for entry in &graph.ratio_catalog {
                if entry.den == 0 {
                    continue;
                }
                let Ok(r) = ExactRat::from_ratio(entry.num, entry.den) else {
                    continue;
                };
                let candidates = match entry.kind.as_str() {
                    "exclusive" => vec![
                        ("add", ExactRat::one().add_ref(&r)),
                        ("sub", ExactRat::one().sub_ref(&r)),
                    ],
                    "inclusive" => vec![("mul", r.clone())],
                    "multiplier" => vec![("mul", r.clone())],
                    _ => Vec::new(),
                };
                for (op, mult) in candidates {
                    let transformed = round_exact(
                        &(&expected_sum * &mult),
                        factor.decimals,
                        factor.rounding_mode,
                    );
                    if preimage(&out_val, factor.decimals, factor.rounding_mode)
                        .contains(&transformed)
                    {
                        anomalies.push(PrefilterAnomaly {
                            code: "hidden_ratio_suspected".to_string(),
                            kind: "M3".to_string(),
                            factor_ids: vec![factor.factor_id.clone()],
                            node_ids: vec![factor.output.clone()],
                            addresses: factor.addresses.clone(),
                            delta: Some(delta.to_decimal_string(factor.decimals)),
                            detail: format!(
                                "catalog ratio '{}' ({} {}/{}) reconciles sum",
                                entry.catalog_id, op, entry.num, entry.den
                            ),
                        });
                    }
                }
            }
        }

        // M4: scale shift 10^{+-3} within exact thousand-scale preimage.
        // Guard against small sums (< 5.00) matching expected_sum / 1000 within +-5.00.
        let thousand = ExactRat::from_i128(1000);
        let tol_k = policy_a_tolerance(factor.decimals, 1000);
        let div_k = &expected_sum / &thousand;
        let mul_k = &expected_sum * &thousand;
        if abs_delta > tol_k
            && ((&div_k - &out_val).abs() <= tol_k || (&mul_k - &out_val).abs() <= tol_k)
        {
            anomalies.push(PrefilterAnomaly {
                code: "scale_shift_1000_suspected".to_string(),
                kind: "M4".to_string(),
                factor_ids: vec![factor.factor_id.clone()],
                node_ids: vec![factor.output.clone()],
                addresses: factor.addresses.clone(),
                delta: Some(delta.to_decimal_string(factor.decimals)),
                detail: "sum matches target under 10^3 scale shift".to_string(),
            });
        }
    }

    // M5: alternative column-role hypothesis check.
    for hyp in &graph.column_role_hypotheses {
        if hyp.factors.is_empty() {
            continue;
        }
        let mut ok = 0usize;
        for f in &hyp.factors {
            if let Some(d) = factor_delta(f, &nodes_by_id, graph.scale_unit) {
                let tol = policy_a_tolerance(f.decimals, f.scale_unit.unwrap_or(graph.scale_unit));
                if d.abs() <= tol {
                    ok += 1;
                }
            }
        }
        if ok == hyp.factors.len() && !failing_prod_deltas.is_empty() {
            let fids: Vec<String> = hyp.factors.iter().map(|f| f.factor_id.clone()).collect();
            let addrs: Vec<Value> = hyp
                .factors
                .iter()
                .flat_map(|f| f.addresses.iter().cloned())
                .collect();
            anomalies.push(PrefilterAnomaly {
                code: "column_role_hypothesis_match".to_string(),
                kind: "M5".to_string(),
                factor_ids: fids,
                node_ids: Vec::new(),
                addresses: addrs,
                delta: None,
                detail: format!(
                    "alternative hypothesis '{}' ({}) satisfies all factors",
                    hyp.hypothesis_id, hyp.label
                ),
            });
        }
    }

    // M6: compensating +delta / -delta cancellation where sum holds but >= 2 child products fail.
    if failing_prod_deltas.len() >= 2 {
        for (sum_f, sum_d) in &sum_factors {
            let tol =
                policy_a_tolerance(sum_f.decimals, sum_f.scale_unit.unwrap_or(graph.scale_unit));
            if sum_d.abs() > tol {
                continue;
            }
            let members: Vec<&(&MathFactor, ExactRat)> = failing_prod_deltas
                .iter()
                .filter(|(pf, _)| sum_f.inputs.contains(&pf.output))
                .collect();
            if members.len() >= 2 {
                let mut cancel = ExactRat::zero();
                for (_, pd) in &members {
                    cancel = &cancel + pd;
                }
                if cancel.abs() <= tol {
                    let mut fids = vec![sum_f.factor_id.clone()];
                    let mut nids = vec![sum_f.output.clone()];
                    for (pf, _) in &members {
                        fids.push(pf.factor_id.clone());
                        nids.push(pf.output.clone());
                    }
                    let addrs = addresses_for(&nodes_by_id, &nids, &sum_f.addresses);
                    anomalies.push(PrefilterAnomaly {
                        code: "low_algebraic_observability".to_string(),
                        kind: "M6".to_string(),
                        factor_ids: fids,
                        node_ids: nids,
                        addresses: addrs,
                        delta: Some(cancel.to_decimal_string(sum_f.decimals)),
                        detail: "cancelling residuals mask errors inside aggregate sum".to_string(),
                    });
                }
            }
        }
    }

    // M7: low algebraic observability when multiple absent/gap inputs enter a sum.
    for factor in &graph.factors {
        if factor.kind != FactorKind::Sum {
            continue;
        }
        let unknown_nodes: Vec<String> = factor
            .inputs
            .iter()
            .filter(|id| {
                nodes_by_id
                    .get(id.as_str())
                    .is_some_and(|n| matches!(n.state, NodeState::Absent | NodeState::Gap))
            })
            .cloned()
            .collect();
        if unknown_nodes.len() >= 2 {
            let addrs = addresses_for(&nodes_by_id, &unknown_nodes, &factor.addresses);
            anomalies.push(PrefilterAnomaly {
                code: "low_algebraic_observability".to_string(),
                kind: "M7".to_string(),
                factor_ids: vec![factor.factor_id.clone()],
                node_ids: unknown_nodes,
                addresses: addrs,
                delta: None,
                detail: "multiple absent/gap terms reduce algebraic identifiability".to_string(),
            });
        }
    }

    anomalies
}
