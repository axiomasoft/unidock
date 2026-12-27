//! Worklist HC4-revise / AC-3 over exact rational intervals and component decomposition.

mod eval;
mod tighten;

use std::collections::{HashMap, HashSet, VecDeque};

use anyhow::Result;
use eval::{CompiledFactor, eval_factor_consistent};
use tighten::tighten_factor;

use crate::graph::{ComponentResult, ComponentStatus, FactorKind, MathGraph, NodeState};
use crate::interval::RatInterval;
use crate::rational::ExactRat;
use crate::rounding::SumPolicy;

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

    let (compiled, node_to_factors) = compile_factors(graph, &node_index)?;
    let inconsistent_factors = run_worklist(&compiled, &node_to_factors, &mut domains);
    let components = decompose_components(
        graph,
        &compiled,
        &node_to_factors,
        &domains,
        &inconsistent_factors,
    );

    Ok(Hc4Output {
        components,
        requires_int64_fallback,
        requires_audit_nodes,
    })
}

fn compile_factors<'a>(
    graph: &'a MathGraph,
    node_index: &HashMap<&str, usize>,
) -> Result<(Vec<CompiledFactor<'a>>, Vec<Vec<usize>>)> {
    let mut compiled: Vec<CompiledFactor<'a>> = Vec::with_capacity(graph.factors.len());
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
    Ok((compiled, node_to_factors))
}

fn run_worklist(
    compiled: &[CompiledFactor<'_>],
    node_to_factors: &[Vec<usize>],
    domains: &mut [Option<RatInterval>],
) -> Vec<bool> {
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
        let ok = tighten_factor(&compiled[f_idx], domains, &mut changed_nodes);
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
    inconsistent_factors
}

fn decompose_components(
    graph: &MathGraph,
    compiled: &[CompiledFactor<'_>],
    node_to_factors: &[Vec<usize>],
    domains: &[Option<RatInterval>],
    inconsistent_factors: &[bool],
) -> Vec<ComponentResult> {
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
                inconsistent_factors[fi] || !eval_factor_consistent(&compiled[fi], domains, None)
            })
            .collect();

        let status = if failing.is_empty() {
            ComponentStatus::Consistent
        } else {
            let all_ok_under_b = failing.iter().all(|&fi| {
                compiled[fi].raw.kind == FactorKind::Sum
                    && eval_factor_consistent(&compiled[fi], domains, Some(SumPolicy::PolicyB))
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
    components
}
