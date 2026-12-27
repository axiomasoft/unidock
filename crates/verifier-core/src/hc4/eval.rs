//! Factor compilation types and exact interval consistency checks for HC4.

use crate::graph::{FactorKind, MathFactor};
use crate::interval::RatInterval;
use crate::rational::ExactRat;
use crate::rounding::{SumPolicy, policy_a_tolerance, policy_b_tolerance, preimage, round_exact};

pub(super) struct CompiledFactor<'a> {
    pub(super) raw: &'a MathFactor,
    pub(super) inputs: Vec<usize>,
    pub(super) output: usize,
    pub(super) addon: Option<usize>,
    pub(super) const_prod: ExactRat,
    pub(super) ratio: Option<ExactRat>,
    pub(super) scale_unit: u64,
}

pub(super) fn eval_factor_consistent(
    cf: &CompiledFactor<'_>,
    domains: &[Option<RatInterval>],
    override_policy: Option<SumPolicy>,
) -> bool {
    let Some(out_dom) = domains[cf.output].as_ref() else {
        return true;
    };
    let policy = override_policy.unwrap_or(cf.raw.sum_policy);

    match cf.raw.kind {
        FactorKind::Sum | FactorKind::LinearExact => eval_sum(cf, domains, out_dom, policy),
        FactorKind::ProdRound => eval_prod_round(cf, domains, out_dom),
        FactorKind::DualProdRound => eval_dual_prod_round(cf, domains, out_dom),
        FactorKind::RatioRound => eval_ratio_round(cf, domains, out_dom),
    }
}

fn eval_sum(
    cf: &CompiledFactor<'_>,
    domains: &[Option<RatInterval>],
    out_dom: &RatInterval,
    policy: SumPolicy,
) -> bool {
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

fn eval_prod_round(
    cf: &CompiledFactor<'_>,
    domains: &[Option<RatInterval>],
    out_dom: &RatInterval,
) -> bool {
    let addon_dom = cf.addon.and_then(|idx| domains[idx].as_ref());
    let tol = policy_a_tolerance(cf.raw.decimals, cf.scale_unit);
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
                    Some(a) => &round_exact(&acc, cf.raw.decimals, cf.raw.rounding_mode) + a,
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

fn eval_dual_prod_round(
    cf: &CompiledFactor<'_>,
    domains: &[Option<RatInterval>],
    out_dom: &RatInterval,
) -> bool {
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
        let var_a = &round_exact(&prod_a, cf.raw.decimals, cf.raw.rounding_mode) + &addon_pt;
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
            let var_b = &round_exact(&prod_b, cf.raw.decimals, cf.raw.rounding_mode) + &addon_pt;
            if (&var_b - out_pt).abs() <= tol {
                return true;
            }
        }
        return false;
    }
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

fn eval_ratio_round(
    cf: &CompiledFactor<'_>,
    domains: &[Option<RatInterval>],
    out_dom: &RatInterval,
) -> bool {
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
