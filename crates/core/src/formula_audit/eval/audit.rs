//! Two-tier sheet formula auditor orchestration.

use super::super::ast::{Expr, parse_formula};
use super::super::graph::{analyze_graph, collect_dependencies, has_external_ref};
use super::super::oracle::{
    ExternalLinkPolicy, LEVEL2_FUNCTIONS, OracleConfig, OracleRequest, PRECISION_TAG_IEEE754,
    ShadowFormulaOracle, call_oracle_tagged,
};
use super::{AuditCell, AuditFinding, AuditOutcome, CellVal, EvalCtx, eval_expr};
use std::collections::{BTreeMap, BTreeSet, HashSet};

fn first_unsupported_fn(expr: &Expr) -> Option<String> {
    match expr {
        Expr::Call(name, args) => {
            if LEVEL2_FUNCTIONS.contains(&name.as_str()) {
                return Some(name.clone());
            }
            for a in args {
                if let Some(found) = first_unsupported_fn(a) {
                    return Some(found);
                }
            }
            None
        }
        Expr::Unary(_, inner) => first_unsupported_fn(inner),
        Expr::Binary(_, l, r) => first_unsupported_fn(l).or_else(|| first_unsupported_fn(r)),
        _ => None,
    }
}

/// Runs the 2-tier formula auditor over a sheet's cells (strictly outside DB transactions).
pub fn audit_sheet(
    cells: &BTreeMap<String, AuditCell>,
    oracle: Option<&dyn ShadowFormulaOracle>,
    config: &OracleConfig,
) -> Vec<AuditFinding> {
    let mut parsed = BTreeMap::new();
    let mut deps = BTreeMap::new();
    let mut parse_errors = BTreeMap::new();

    for (key, cell) in cells {
        let Some(src) = &cell.formula else {
            continue;
        };
        match parse_formula(src) {
            Ok(expr) => {
                let mut d = BTreeSet::new();
                collect_dependencies(&expr, &mut d);
                deps.insert(key.clone(), d);
                parsed.insert(key.clone(), expr);
            }
            Err(e) => {
                parse_errors.insert(key.clone(), e.to_string());
            }
        }
    }

    let plan = analyze_graph(&deps);
    let mut ctx = EvalCtx {
        cells,
        parsed: &parsed,
        values: cells
            .iter()
            .filter(|(_, c)| c.formula.is_none())
            .map(|(k, c)| (k.clone(), c.cached.clone()))
            .collect(),
        in_cycle: &plan.in_cycle,
    };

    let mut findings = Vec::new();
    let mut seen: HashSet<&str> = plan.topo_order.iter().map(String::as_str).collect();
    let mut eval_keys: Vec<String> = plan.topo_order.clone();
    for k in parsed.keys() {
        if seen.insert(k.as_str()) {
            eval_keys.push(k.clone());
        }
    }

    for key in eval_keys {
        let Some(cell) = cells.get(&key) else {
            continue;
        };
        let Some(expr) = parsed.get(&key) else {
            continue;
        };
        let outcome = evaluate_cell_outcome(&mut ctx, &plan, &key, cell, expr, oracle, config);
        findings.push(AuditFinding {
            cell: key,
            address: cell.address.clone(),
            outcome,
        });
    }

    for (key, detail) in parse_errors {
        let addr = cells[&key].address.clone();
        findings.push(AuditFinding {
            cell: key,
            address: addr,
            outcome: AuditOutcome::ParseError { detail },
        });
    }
    findings
}

fn evaluate_cell_outcome(
    ctx: &mut EvalCtx<'_>,
    plan: &super::super::graph::DependencyPlan,
    key: &str,
    cell: &AuditCell,
    expr: &Expr,
    oracle: Option<&dyn ShadowFormulaOracle>,
    config: &OracleConfig,
) -> AuditOutcome {
    if plan.in_cycle.contains(key) {
        let chain = plan
            .cycles
            .iter()
            .find(|c| c.iter().any(|item| item == key))
            .cloned()
            .unwrap_or_else(|| vec![key.to_owned()]);
        return AuditOutcome::Cycle { chain };
    }
    if has_external_ref(expr) {
        return match config.external_links {
            ExternalLinkPolicy::Refuse => AuditOutcome::ExternalLinkRefused,
            ExternalLinkPolicy::Cached => AuditOutcome::ExternalLinkCached,
        };
    }
    if let Some(fn_name) = first_unsupported_fn(expr) {
        if let Some(or) = oracle
            && let Some(src) = &cell.formula
        {
            let req = OracleRequest {
                cell: key.to_owned(),
                formula: src.clone(),
                config: config.clone(),
            };
            return match call_oracle_tagged(or, &req) {
                Ok(resp) => AuditOutcome::ShadowOracleResult {
                    value: resp.value_lexeme,
                    precision_tag: PRECISION_TAG_IEEE754.to_owned(),
                    engine: resp.engine,
                },
                Err(_) => AuditOutcome::UnsupportedFunction { name: fn_name },
            };
        }
        return AuditOutcome::UnsupportedFunction { name: fn_name };
    }
    let computed = eval_expr(ctx, expr);
    ctx.values.insert(key.to_owned(), computed.clone());
    match &computed {
        CellVal::Gap(reason) => AuditOutcome::GapPropagated {
            reason: reason.clone(),
        },
        CellVal::Error(e) if e.starts_with("#UNSUPPORTED:") => AuditOutcome::UnsupportedFunction {
            name: e.trim_start_matches("#UNSUPPORTED:").to_owned(),
        },
        _ => match &cell.cached {
            CellVal::Absent => AuditOutcome::MissingCache {
                computed: computed.to_lexeme(),
            },
            CellVal::Gap(reason) => AuditOutcome::GapPropagated {
                reason: reason.clone(),
            },
            cached if cached == &computed => AuditOutcome::Match {
                computed: computed.to_lexeme(),
            },
            cached => AuditOutcome::StaleCache {
                computed: computed.to_lexeme(),
                cached: cached.to_lexeme(),
            },
        },
    }
}
