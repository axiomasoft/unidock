"""Exact rational single-variable algebraic inversion and candidate assumption costing."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from fractions import Fraction

from adapters.ocr.verifier.hc4 import eval_factor_consistent
from adapters.ocr.verifier.models import (
    MathFactor,
    MathNode,
    RatInterval,
    parse_exact_decimal,
    parse_exact_fraction,
    round_fraction,
)


def _node_fraction(nodes_by_id: Mapping[str, MathNode], nid: str) -> Fraction | None:
    node = nodes_by_id.get(nid)
    return parse_exact_fraction(node.observed_value) if node is not None else None


def _sum_inputs_excluding(
    factor: MathFactor,
    nodes_by_id: Mapping[str, MathNode],
    *,
    exclude_id: str | None = None,
) -> tuple[Fraction | None, int]:
    acc = Fraction(0)
    excluded_sign = 1
    for i, nid in enumerate(factor.inputs):
        sign = factor.signs[i] if i < len(factor.signs) else 1
        if nid == exclude_id:
            excluded_sign = sign
            continue
        node = nodes_by_id.get(nid)
        if node is None:
            return None, excluded_sign
        if node.state == "empty":
            continue
        val = parse_exact_fraction(node.observed_value)
        if val is None:
            return None, excluded_sign
        acc += -val if sign < 0 else val
    return acc, excluded_sign


def _solve_sum_var(
    factor: MathFactor,
    target_node_id: str,
    nodes_by_id: Mapping[str, MathNode],
) -> Fraction | None:
    if target_node_id == factor.output:
        acc, _ = _sum_inputs_excluding(factor, nodes_by_id)
        return acc
    if target_node_id not in factor.inputs:
        return None
    out_v = _node_fraction(nodes_by_id, factor.output)
    if out_v is None:
        return None
    acc, t_sign = _sum_inputs_excluding(factor, nodes_by_id, exclude_id=target_node_id)
    if acc is None:
        return None
    diff = out_v - acc
    return -diff if t_sign < 0 else diff


def _prod_const_and_addon(
    factor: MathFactor,
    nodes_by_id: Mapping[str, MathNode],
) -> tuple[Fraction, Fraction] | None:
    const_prod = Fraction(1)
    for cf in factor.const_factors:
        val = parse_exact_fraction(cf)
        if val is None:
            return None
        const_prod *= val
    addon = Fraction(0)
    if factor.addon_node is not None:
        av = _node_fraction(nodes_by_id, factor.addon_node)
        if av is None:
            return None
        addon = av
    return const_prod, addon


def _solve_prod_var(
    factor: MathFactor,
    target_node_id: str,
    nodes_by_id: Mapping[str, MathNode],
) -> Fraction | None:
    pair = _prod_const_and_addon(factor, nodes_by_id)
    if pair is None:
        return None
    const_prod, addon = pair
    if target_node_id == factor.output:
        prod = const_prod
        for nid in factor.inputs:
            val = _node_fraction(nodes_by_id, nid)
            if val is None:
                return None
            prod *= val
        return round_fraction(prod, factor.decimals, factor.rounding_mode) + addon
    if target_node_id not in factor.inputs:
        return None
    out_v = _node_fraction(nodes_by_id, factor.output)
    if out_v is None:
        return None
    denom = const_prod
    for nid in factor.inputs:
        if nid == target_node_id:
            continue
        val = _node_fraction(nodes_by_id, nid)
        if val is None:
            return None
        denom *= val
    if denom == 0:
        return None
    return round_fraction(
        (out_v - addon) / denom,
        nodes_by_id[target_node_id].decimals,
        factor.rounding_mode,
    )


def _solve_ratio_var(
    factor: MathFactor,
    target_node_id: str,
    nodes_by_id: Mapping[str, MathNode],
) -> Fraction | None:
    if factor.ratio is None or factor.ratio[1] == 0 or not factor.inputs:
        return None
    ratio = Fraction(factor.ratio[0], factor.ratio[1])
    if target_node_id == factor.output:
        val = _node_fraction(nodes_by_id, factor.inputs[0])
        return round_fraction(val * ratio, factor.decimals, factor.rounding_mode) if val is not None else None
    if target_node_id == factor.inputs[0] and ratio != 0:
        out_v = _node_fraction(nodes_by_id, factor.output)
        if out_v is None:
            return None
        return round_fraction(out_v / ratio, nodes_by_id[target_node_id].decimals, factor.rounding_mode)
    return None


def _solve_single_variable(
    factor: MathFactor,
    target_node_id: str,
    nodes_by_id: Mapping[str, MathNode],
    *,
    default_scale: int,
) -> Fraction | None:
    """Exact algebraic inversion over Q for single-variable repair suggestions."""
    del default_scale
    if factor.output not in nodes_by_id:
        return None
    if factor.kind in ("sum", "linear_exact"):
        return _solve_sum_var(factor, target_node_id, nodes_by_id)
    if factor.kind in ("prod_round", "dual_prod_round"):
        return _solve_prod_var(factor, target_node_id, nodes_by_id)
    if factor.kind == "ratio_round":
        return _solve_ratio_var(factor, target_node_id, nodes_by_id)
    return None


def _node_assumption_cost(
    node: MathNode,
    suggested: Fraction | None,
    *,
    oov_prior: Decimal,
    in_sum_only: bool,
) -> Decimal:
    if suggested is not None and node.candidates:
        best_nll: Decimal | None = None
        obs_nll: Decimal | None = None
        obs_f = parse_exact_fraction(node.observed_value)
        for cand in node.candidates:
            cf = parse_exact_fraction(cand.value)
            cnll = parse_exact_decimal(cand.nll)
            if cf is None or cnll is None:
                continue
            if obs_f is not None and cf == obs_f:
                obs_nll = cnll if obs_nll is None else min(obs_nll, cnll)
            if cf == suggested:
                best_nll = cnll if best_nll is None else min(best_nll, cnll)
        if best_nll is not None:
            delta = best_nll - (obs_nll if obs_nll is not None else Decimal("0"))
            return max(Decimal("0.01"), delta)
    if in_sum_only and node.role in ("total", "grand_total", "subtotal"):
        return oov_prior + Decimal("0.50")
    return oov_prior


def _verify_suggestion_restores_factor(
    factor: MathFactor,
    node_id: str,
    suggested: Fraction,
    nodes_by_id: Mapping[str, MathNode],
    base_domains: Mapping[str, RatInterval | None],
    *,
    default_scale: int,
) -> bool:
    """Mandatory exact-Q post-verification preventing trickle-flow or McCormick false passes."""
    del nodes_by_id
    trial = dict(base_domains)
    trial[node_id] = RatInterval.point(suggested)
    return eval_factor_consistent(factor, trial, default_scale=default_scale)


__all__ = [
    "_node_assumption_cost",
    "_solve_single_variable",
    "_verify_suggestion_restores_factor",
]
