//! Dependency extraction, Kahn topological order, and Tarjan SCC cycle detection.

use super::ast::{CellRef, Expr};
use std::collections::{BTreeMap, BTreeSet, VecDeque};

pub fn collect_dependencies(expr: &Expr, out: &mut BTreeSet<String>) {
    match expr {
        Expr::Ref(r) if r.external_book.is_none() => {
            out.insert(format_ref(r));
        }
        Expr::Range(a, b) if a.external_book.is_none() && b.external_book.is_none() => {
            let (c1, c2) = (a.col.min(b.col), a.col.max(b.col));
            let (r1, r2) = (a.row.min(b.row), a.row.max(b.row));
            let count = u64::from(c2 - c1 + 1) * u64::from(r2 - r1 + 1);
            if count <= 10_000 {
                for r in r1..=r2 {
                    for c in c1..=c2 {
                        let col = unidock_model::column(c).unwrap_or_default();
                        let cell = format!("{col}{r}");
                        if let Some(sheet) = &a.sheet {
                            out.insert(format!("{sheet}!{cell}"));
                        } else {
                            out.insert(cell);
                        }
                    }
                }
            }
        }
        Expr::Unary(_, inner) => collect_dependencies(inner, out),
        Expr::Binary(_, l, r) => {
            collect_dependencies(l, out);
            collect_dependencies(r, out);
        }
        Expr::Call(_, args) => {
            for a in args {
                collect_dependencies(a, out);
            }
        }
        _ => {}
    }
}

fn format_ref(r: &CellRef) -> String {
    let a1 = r.a1();
    match &r.sheet {
        Some(sh) => format!("{sh}!{a1}"),
        None => a1,
    }
}

pub fn has_external_ref(expr: &Expr) -> bool {
    match expr {
        Expr::Ref(r) => r.external_book.is_some(),
        Expr::Range(a, b) => a.external_book.is_some() || b.external_book.is_some(),
        Expr::Unary(_, inner) => has_external_ref(inner),
        Expr::Binary(_, l, r) => has_external_ref(l) || has_external_ref(r),
        Expr::Call(_, args) => args.iter().any(has_external_ref),
        _ => false,
    }
}

pub fn contains_subtotal_call(expr: &Expr) -> bool {
    match expr {
        Expr::Call(name, _) if name == "SUBTOTAL" => true,
        Expr::Call(_, args) => args.iter().any(contains_subtotal_call),
        Expr::Unary(_, inner) => contains_subtotal_call(inner),
        Expr::Binary(_, l, r) => contains_subtotal_call(l) || contains_subtotal_call(r),
        _ => false,
    }
}

pub struct DependencyPlan {
    pub topo_order: Vec<String>,
    pub cycles: Vec<Vec<String>>,
    pub in_cycle: BTreeSet<String>,
}

/// Runs Kahn topological sort and Tarjan SCC to detect self-loops and multi-node cycles.
pub fn analyze_graph(deps: &BTreeMap<String, BTreeSet<String>>) -> DependencyPlan {
    let mut nodes: BTreeSet<String> = deps.keys().cloned().collect();
    for ds in deps.values() {
        nodes.extend(ds.iter().cloned());
    }
    let mut in_deg: BTreeMap<String, usize> = nodes.iter().map(|n| (n.clone(), 0)).collect();
    let mut rev: BTreeMap<String, Vec<String>> = BTreeMap::new();
    for (node, ds) in deps {
        for d in ds {
            *in_deg.entry(node.clone()).or_default() += 1;
            rev.entry(d.clone()).or_default().push(node.clone());
        }
    }
    let mut q: VecDeque<String> = in_deg
        .iter()
        .filter(|(_, deg)| **deg == 0)
        .map(|(n, _)| n.clone())
        .collect();
    let mut topo_order = Vec::with_capacity(nodes.len());
    while let Some(u) = q.pop_front() {
        topo_order.push(u.clone());
        if let Some(users) = rev.get(&u) {
            for v in users {
                if let Some(d) = in_deg.get_mut(v) {
                    *d -= 1;
                    if *d == 0 {
                        q.push_back(v.clone());
                    }
                }
            }
        }
    }

    // Tarjan SCC on remaining nodes for exact cycle reporting.
    let node_list: Vec<String> = nodes.into_iter().collect();
    let idx_map: BTreeMap<&str, usize> = node_list
        .iter()
        .enumerate()
        .map(|(i, s)| (s.as_str(), i))
        .collect();
    let mut index = 0usize;
    let mut indices = vec![None::<usize>; node_list.len()];
    let mut lowlink = vec![0usize; node_list.len()];
    let mut on_stack = vec![false; node_list.len()];
    let mut stack = Vec::new();
    let mut cycles = Vec::new();
    let mut in_cycle = BTreeSet::new();

    #[allow(clippy::too_many_arguments)]
    fn tarjan(
        u: usize,
        node_list: &[String],
        deps: &BTreeMap<String, BTreeSet<String>>,
        idx_map: &BTreeMap<&str, usize>,
        index: &mut usize,
        indices: &mut [Option<usize>],
        lowlink: &mut [usize],
        on_stack: &mut [bool],
        stack: &mut Vec<usize>,
        cycles: &mut Vec<Vec<String>>,
        in_cycle: &mut BTreeSet<String>,
    ) {
        indices[u] = Some(*index);
        lowlink[u] = *index;
        *index += 1;
        stack.push(u);
        on_stack[u] = true;
        if let Some(ds) = deps.get(&node_list[u]) {
            for d in ds {
                if let Some(&v) = idx_map.get(d.as_str()) {
                    if indices[v].is_none() {
                        tarjan(
                            v, node_list, deps, idx_map, index, indices, lowlink, on_stack, stack,
                            cycles, in_cycle,
                        );
                        lowlink[u] = lowlink[u].min(lowlink[v]);
                    } else if on_stack[v] {
                        lowlink[u] = lowlink[u].min(indices[v].unwrap());
                    }
                }
            }
        }
        if lowlink[u] == indices[u].unwrap() {
            let mut scc = Vec::new();
            loop {
                let w = stack.pop().unwrap();
                on_stack[w] = false;
                scc.push(node_list[w].clone());
                if w == u {
                    break;
                }
            }
            let self_loop = scc.len() == 1
                && deps
                    .get(&scc[0])
                    .is_some_and(|ds| ds.contains(&scc[0]));
            if scc.len() > 1 || self_loop {
                for n in &scc {
                    in_cycle.insert(n.clone());
                }
                cycles.push(scc);
            }
        }
    }

    for i in 0..node_list.len() {
        if indices[i].is_none() {
            tarjan(
                i,
                &node_list,
                deps,
                &idx_map,
                &mut index,
                &mut indices,
                &mut lowlink,
                &mut on_stack,
                &mut stack,
                &mut cycles,
                &mut in_cycle,
            );
        }
    }
    DependencyPlan {
        topo_order,
        cycles,
        in_cycle,
    }
}
