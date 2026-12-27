//! HC4-revise interval tightening for sum and linear-exact factors.

use super::eval::{CompiledFactor, eval_factor_consistent};
use crate::graph::FactorKind;
use crate::interval::RatInterval;
use crate::rational::ExactRat;
use crate::rounding::{SumPolicy, policy_a_tolerance, policy_b_tolerance};

/// Tighten variable domains for a single `sum` or `prod_round` factor (HC4-revise step).
/// Returns `false` if a domain becomes empty (inconsistent).
pub(super) fn tighten_factor(
    cf: &CompiledFactor<'_>,
    domains: &mut [Option<RatInterval>],
    changed_nodes: &mut Vec<usize>,
) -> bool {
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
