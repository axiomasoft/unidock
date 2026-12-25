//! Worklist HC4-revise / AC-3 over exact rational intervals and component decomposition.

use std::collections::{HashMap, HashSet, VecDeque};

use anyhow::Result;

use crate::graph::{
    ComponentResult, ComponentStatus, FactorKind, MathFactor, MathGraph, NodeState,
};
use crate::interval::RatInterval;
use crate::rational::ExactRat;
use crate::rounding::{SumPolicy, policy_a_tolerance, policy_b_tolerance, preimage, round_exact};

struct CompiledFactor<'a> {
    raw: &'a MathFactor,
    inputs: Vec<usize>,
    output: usize,
    addon: Option<usize>,
    const_prod: ExactRat,
    ratio: Option<ExactRat>,
    scale_unit: u64,
}

fn eval_factor_consistent(
    cf: &CompiledFactor<'_>,
    domains: &[Option<RatInterval>],
    override_policy: Option<SumPolicy>,
) -> bool {
    let Some(out_dom) = domains[cf.output].as_ref() else {
        return true;
    };
    let policy = override_policy.unwrap_or(cf.raw.sum_policy);

    match cf.raw.kind {
        FactorKind::Sum | FactorKind::LinearExact => {
            let mut sum_dom = RatInterval::point(ExactRat::zero());
            let mut term_count = 0usize;
            let mut has_negative = false;
            for (pos, &inp_idx) in cf.inputs.iter().enumerate() {
                let Some(d) = domains[inp_idx].as_ref() else {
                    continue;
                };
                term_count += 1;
                let sign = cf.raw.signs.get(pos).copied().unwrap_or(1);
                let signed = if sign < 0 {
                    has_negative = true;
                    d.neg()
                } else {
                    if d.lo.as_ref().is_some_and(ExactRat::is_negative) {
                        has_negative = true;
                    }
                    d.clone()
                };
                sum_dom = sum_dom.add(&signed);
            }
            let tol = if cf.raw.kind == FactorKind::LinearExact {
                ExactRat::zero()
            } else {
                match policy {
                    SumPolicy::PolicyA => policy_a_tolerance(cf.raw.decimals, cf.scale_unit),
                    SumPolicy::PolicyB => policy_b_tolerance(
                        term_count,
                        cf.raw.decimals,
                        cf.raw.rounding_mode,
                        has_negative,
                        cf.scale_unit,
                    ),
                }
            };
            let target = out_dom.expand(&tol);
            !sum_dom.intersect(&target).is_empty()
        }
        FactorKind::ProdRound => {
            let addon_dom = cf.addon.and_then(|idx| domains[idx].as_ref());
            let tol = policy_a_tolerance(cf.raw.decimals, cf.scale_unit);
            // Fast point-only path avoids constructing intervals or preimages.
            if let Some(out_pt) = out_dom.as_point() {
                let addon_pt = addon_dom.and_then(RatInterval::as_point);
                if addon_dom.is_none() || addon_pt.is_some() {
                    let mut acc = cf.const_prod.clone();
                    let mut all_pt = true;
                    for &inp_idx in &cf.inputs {
                        let Some(d) = domains[inp_idx].as_ref() else {
                            return true;
                        };
                        if let Some(p) = d.as_point() {
                            acc = &acc * p;
                        } else {
                            all_pt = false;
                            break;
                        }
                    }
                    if all_pt {
                        let expected = match addon_pt {
                            Some(a) => {
                                &round_exact(&acc, cf.raw.decimals, cf.raw.rounding_mode) + a
                            }
                            None => round_exact(&acc, cf.raw.decimals, cf.raw.rounding_mode),
                        };
                        if (&expected - out_pt).abs() <= tol {
                            return true;
                        }
                        if tol.is_zero() {
                            return false;
                        }
                        return preimage(out_pt, cf.raw.decimals, cf.raw.rounding_mode)
                            .expand(&tol)
                            .contains(&match addon_pt {
                                Some(a) => &acc + a,
                                None => acc,
                            });
                    }
                }
            }
            let mut prod = RatInterval::point(cf.const_prod.clone());
            for &inp_idx in &cf.inputs {
                let Some(d) = domains[inp_idx].as_ref() else {
                    return true;
                };
                prod = prod.mul(d);
            }
            let lhs = match addon_dom {
                Some(a) => prod.add(a),
                None => prod,
            };
            if let Some(out_pt) = out_dom.as_point() {
                let pre = preimage(out_pt, cf.raw.decimals, cf.raw.rounding_mode).expand(&tol);
                !lhs.intersect(&pre).is_empty()
            } else {
                let target = out_dom.expand(&tol);
                !lhs.intersect(&target).is_empty()
            }
        }
        FactorKind::DualProdRound => {
            // Variant A: round(prod * k) + addon; Variant B: round(q * round(p * k)) + addon.
            let addon_pt = cf
                .addon
                .and_then(|idx| domains[idx].as_ref())
                .and_then(RatInterval::as_point)
                .cloned()
                .unwrap_or_else(ExactRat::zero);
            let tol = policy_a_tolerance(cf.raw.decimals, cf.scale_unit);
            let mut all_points = true;
            let mut pts = Vec::with_capacity(cf.inputs.len());
            for &inp_idx in &cf.inputs {
                if let Some(pt) = domains[inp_idx].as_ref().and_then(RatInterval::as_point) {
                    pts.push(pt);
                } else {
                    all_points = false;
                    break;
                }
            }
            if all_points && let Some(out_pt) = out_dom.as_point() {
                let mut prod_a = cf.const_prod.clone();
                for pt in &pts {
                    prod_a = &prod_a * *pt;
                }
                let var_a =
                    &round_exact(&prod_a, cf.raw.decimals, cf.raw.rounding_mode) + &addon_pt;
                if (&var_a - out_pt).abs() <= tol {
                    return true;
                }
                if pts.len() >= 2 && !cf.const_prod.is_zero() {
                    let unit_scaled = round_exact(
                        &(pts[1] * &cf.const_prod),
                        cf.raw.decimals,
                        cf.raw.rounding_mode,
                    );
                    let mut prod_b = pts[0] * &unit_scaled;
                    for pt in &pts[2..] {
                        prod_b = &prod_b * *pt;
                    }
                    let var_b =
                        &round_exact(&prod_b, cf.raw.decimals, cf.raw.rounding_mode) + &addon_pt;
                    if (&var_b - out_pt).abs() <= tol {
                        return true;
                    }
                }
                return false;
            }
            // Interval fallback when any input/output is unknown (absent/gap).
            let mut prod = RatInterval::point(cf.const_prod.clone());
            for &inp_idx in &cf.inputs {
                let Some(d) = domains[inp_idx].as_ref() else {
                    return true;
                };
                prod = prod.mul(d);
            }
            let addon_dom = cf
                .addon
                .and_then(|idx| domains[idx].as_ref())
                .cloned()
                .unwrap_or_else(|| RatInterval::point(ExactRat::zero()));
            let pre = match out_dom.as_point() {
                Some(p) => preimage(p, cf.raw.decimals, cf.raw.rounding_mode).expand(&tol),
                None => out_dom.expand(&tol),
            };
            !prod.add(&addon_dom).intersect(&pre).is_empty()
        }
        FactorKind::RatioRound => {
            let Some(ratio) = &cf.ratio else {
                return true;
            };
            let Some(inp_idx) = cf.inputs.first().copied() else {
                return true;
            };
            let Some(inp_dom) = domains[inp_idx].as_ref() else {
                return true;
            };
            let tol = policy_a_tolerance(cf.raw.decimals, cf.scale_unit);
            if let (Some(inp_pt), Some(out_pt)) = (inp_dom.as_point(), out_dom.as_point()) {
                let exp = round_exact(&(inp_pt * ratio), cf.raw.decimals, cf.raw.rounding_mode);
                return (&exp - out_pt).abs() <= tol;
            }
            let scaled = inp_dom.scale(ratio);
            let pre = match out_dom.as_point() {
                Some(p) => preimage(p, cf.raw.decimals, cf.raw.rounding_mode).expand(&tol),
                None => out_dom.expand(&tol),
            };
            !scaled.intersect(&pre).is_empty()
        }
    }
}

/// Tighten variable domains for a single `sum` or `prod_round` factor (HC4-revise step).
fn tighten_factor(
    cf: &CompiledFactor<'_>,
    domains: &mut [Option<RatInterval>],
    changed_nodes: &mut Vec<usize>,
) -> bool {
    // Returns false if a domain becomes empty (inconsistent).
    if cf.raw.kind == FactorKind::Sum || cf.raw.kind == FactorKind::LinearExact {
        let Some(out_dom) = domains[cf.output].clone() else {
            return true;
        };
        let mut unknowns = Vec::new();
        let mut sum_dom = RatInterval::point(ExactRat::zero());
        let mut term_count = 0usize;
        let mut has_negative = false;
        for (pos, &inp_idx) in cf.inputs.iter().enumerate() {
            let Some(d) = domains[inp_idx].as_ref() else {
                continue;
            };
            term_count += 1;
            let sign = cf.raw.signs.get(pos).copied().unwrap_or(1);
            if sign < 0 || d.lo.as_ref().is_some_and(ExactRat::is_negative) {
                has_negative = true;
            }
            if d.as_point().is_none() {
                unknowns.push((inp_idx, sign));
            }
            sum_dom = sum_dom.add(&if sign < 0 { d.neg() } else { d.clone() });
        }
        let tol = if cf.raw.kind == FactorKind::LinearExact {
            ExactRat::zero()
        } else {
            match cf.raw.sum_policy {
                SumPolicy::PolicyA => policy_a_tolerance(cf.raw.decimals, cf.scale_unit),
                SumPolicy::PolicyB => policy_b_tolerance(
                    term_count,
                    cf.raw.decimals,
                    cf.raw.rounding_mode,
                    has_negative,
                    cf.scale_unit,
                ),
            }
        };
        let expanded_out = out_dom.expand(&tol);
        if sum_dom.intersect(&expanded_out).is_empty() {
            return false;
        }
        // Only tighten output if it is not yet a point.
        if out_dom.as_point().is_none() {
            let new_out = out_dom.intersect(&sum_dom.expand(&tol));
            if new_out.is_empty() {
                return false;
            }
            if new_out != out_dom {
                domains[cf.output] = Some(new_out);
                changed_nodes.push(cf.output);
            }
        } else if unknowns.len() == 1 {
            // Backward propagation when a single input is absent/gap.
            let (u_idx, u_sign) = unknowns[0];
            let mut rest = RatInterval::point(ExactRat::zero());
            for (pos, &inp_idx) in cf.inputs.iter().enumerate() {
                if inp_idx == u_idx {
                    continue;
                }
                if let Some(d) = domains[inp_idx].as_ref() {
                    let sign = cf.raw.signs.get(pos).copied().unwrap_or(1);
                    rest = rest.add(&if sign < 0 { d.neg() } else { d.clone() });
                }
            }
            let diff = expanded_out.sub(&rest);
            let candidate = if u_sign < 0 { diff.neg() } else { diff };
            if let Some(cur) = domains[u_idx].clone() {
                let narrowed = cur.intersect(&candidate);
                if narrowed.is_empty() {
                    return false;
                }
                if narrowed != cur {
                    domains[u_idx] = Some(narrowed);
                    changed_nodes.push(u_idx);
                }
            }
        }
        return true;
    }

    eval_factor_consistent(cf, domains, None)
}

#[derive(Clone, Debug)]
pub struct Hc4Output {
    pub components: Vec<ComponentResult>,
    pub requires_int64_fallback: bool,
    pub requires_audit_nodes: Vec<String>,
}

/// Run worklist HC4-revise + BFS component decomposition on a `MathGraph`.
pub fn run_hc4(graph: &MathGraph) -> Result<Hc4Output> {
    let mut node_index: HashMap<&str, usize> = HashMap::with_capacity(graph.nodes.len());
    let mut domains: Vec<Option<RatInterval>> = Vec::with_capacity(graph.nodes.len());
    let mut requires_int64_fallback = false;
    let mut requires_audit_nodes = Vec::new();

    for (idx, node) in graph.nodes.iter().enumerate() {
        node_index.insert(node.node_id.as_str(), idx);
        let dom = node.initial_domain()?;
        if node.state == NodeState::Gap || node.requires_audit {
            requires_audit_nodes.push(node.node_id.clone());
        }
        if let Some(raw) = &node.observed_value
            && let Ok(v) = ExactRat::parse_decimal(raw)
            && v.exceeds_int64_safe_limit(node.decimals)
        {
            requires_int64_fallback = true;
        }
        domains.push(dom);
    }

    let mut compiled: Vec<CompiledFactor<'_>> = Vec::with_capacity(graph.factors.len());
    let mut node_to_factors: Vec<Vec<usize>> = vec![Vec::new(); graph.nodes.len()];

    for f in &graph.factors {
        let Some(&out_idx) = node_index.get(f.output.as_str()) else {
            continue;
        };
        let mut inp_indices = Vec::with_capacity(f.inputs.len());
        let mut valid = true;
        for id in &f.inputs {
            if let Some(&idx) = node_index.get(id.as_str()) {
                inp_indices.push(idx);
            } else {
                valid = false;
                break;
            }
        }
        if !valid {
            continue;
        }
        let addon_idx = f
            .addon_node
            .as_deref()
            .and_then(|id| node_index.get(id).copied());
        let mut const_prod = ExactRat::one();
        for cf in &f.const_factors {
            const_prod = &const_prod * &ExactRat::parse_decimal(cf)?;
        }
        let ratio = match &f.ratio {
            Some(r) => Some(ExactRat::from_ratio(r.num, r.den)?),
            None => None,
        };
        let f_idx = compiled.len();
        for &inp in &inp_indices {
            node_to_factors[inp].push(f_idx);
        }
        node_to_factors[out_idx].push(f_idx);
        if let Some(a) = addon_idx {
            node_to_factors[a].push(f_idx);
        }
        compiled.push(CompiledFactor {
            raw: f,
            inputs: inp_indices,
            output: out_idx,
            addon: addon_idx,
            const_prod,
            ratio,
            scale_unit: f.scale_unit.unwrap_or(graph.scale_unit),
        });
    }

    // Worklist AC-3 / HC4-revise pass.
    let mut in_queue = vec![true; compiled.len()];
    let mut queue: VecDeque<usize> = (0..compiled.len()).collect();
    let mut inconsistent_factors = vec![false; compiled.len()];
    let mut changed_nodes = Vec::new();
    let max_pops = (compiled.len() * 8).max(64);
    let mut pops = 0usize;

    while let Some(f_idx) = queue.pop_front() {
        in_queue[f_idx] = false;
        pops += 1;
        if pops > max_pops {
            break;
        }
        changed_nodes.clear();
        let ok = tighten_factor(&compiled[f_idx], &mut domains, &mut changed_nodes);
        if !ok {
            inconsistent_factors[f_idx] = true;
            continue;
        }
        for &n_idx in &changed_nodes {
            for &adj_f in &node_to_factors[n_idx] {
                if !in_queue[adj_f] && !inconsistent_factors[adj_f] {
                    in_queue[adj_f] = true;
                    queue.push_back(adj_f);
                }
            }
        }
    }

    // Connected component decomposition over factor hypergraph.
    let mut visited_factor = vec![false; compiled.len()];
    let mut components = Vec::new();
    let mut comp_counter = 0usize;

    for start_f in 0..compiled.len() {
        if visited_factor[start_f] {
            continue;
        }
        let mut comp_factors = Vec::new();
        let mut comp_nodes_set = HashSet::new();
        let mut bfs = VecDeque::new();
        visited_factor[start_f] = true;
        bfs.push_back(start_f);

        while let Some(f_idx) = bfs.pop_front() {
            comp_factors.push(f_idx);
            let cf = &compiled[f_idx];
            let mut touch = |n_idx: usize| {
                if comp_nodes_set.insert(n_idx) {
                    for &next_f in &node_to_factors[n_idx] {
                        if !visited_factor[next_f] {
                            visited_factor[next_f] = true;
                            bfs.push_back(next_f);
                        }
                    }
                }
            };
            touch(cf.output);
            for &i in &cf.inputs {
                touch(i);
            }
            if let Some(a) = cf.addon {
                touch(a);
            }
        }

        let failing: Vec<usize> = comp_factors
            .iter()
            .copied()
            .filter(|&fi| {
                inconsistent_factors[fi] || !eval_factor_consistent(&compiled[fi], &domains, None)
            })
            .collect();

        let status = if failing.is_empty() {
            ComponentStatus::Consistent
        } else {
            let all_ok_under_b = failing.iter().all(|&fi| {
                compiled[fi].raw.kind == FactorKind::Sum
                    && eval_factor_consistent(&compiled[fi], &domains, Some(SumPolicy::PolicyB))
            });
            if all_ok_under_b {
                ComponentStatus::RoundingPolicyGap
            } else {
                ComponentStatus::ActiveInconsistent
            }
        };

        let mut node_ids: Vec<String> = comp_nodes_set
            .into_iter()
            .map(|ni| graph.nodes[ni].node_id.clone())
            .collect();
        node_ids.sort();
        let mut factor_ids: Vec<String> = comp_factors
            .iter()
            .map(|&fi| compiled[fi].raw.factor_id.clone())
            .collect();
        factor_ids.sort();
        let mut mus_factors: Vec<String> = failing
            .iter()
            .map(|&fi| compiled[fi].raw.factor_id.clone())
            .collect();
        mus_factors.sort();

        components.push(ComponentResult {
            component_id: format!("c{comp_counter}"),
            status,
            node_ids,
            factor_ids,
            mus_factors,
        });
        comp_counter += 1;
    }

    Ok(Hc4Output {
        components,
        requires_int64_fallback,
        requires_audit_nodes,
    })
}
