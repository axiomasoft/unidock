"""Level 0 structural balance prefilter (M1-M7) over exact Fractions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction

from adapters.ocr.verifier.models import (
    MathFactor,
    MathGraph,
    MathNode,
    PrefilterAnomaly,
    format_fraction,
    parse_exact_fraction,
    policy_a_tolerance,
    preimage_interval,
    round_fraction,
)


def _sum_factor_delta(factor: MathFactor, nodes_by_id: Mapping[str, MathNode], out_val: Fraction) -> Fraction | None:
    acc = Fraction(0)
    for i, nid in enumerate(factor.inputs):
        n = nodes_by_id.get(nid)
        if n is None:
            return None
        if n.state == "empty":
            continue
        val = parse_exact_fraction(n.observed_value)
        if val is None:
            return None
        sign = factor.signs[i] if i < len(factor.signs) else 1
        acc += -val if sign < 0 else val
    return out_val - acc


def _prod_factor_delta(factor: MathFactor, nodes_by_id: Mapping[str, MathNode], out_val: Fraction) -> Fraction | None:
    acc = Fraction(1)
    for nid in factor.inputs:
        n = nodes_by_id.get(nid)
        val = parse_exact_fraction(n.observed_value) if n is not None else None
        if val is None:
            return None
        acc *= val
    for cf in factor.const_factors:
        cf_val = parse_exact_fraction(cf)
        if cf_val is None:
            return None
        acc *= cf_val
    addon = Fraction(0)
    if factor.addon_node is not None:
        an = nodes_by_id.get(factor.addon_node)
        addon_val = parse_exact_fraction(an.observed_value) if an is not None else None
        if addon_val is None:
            return None
        addon = addon_val
    return out_val - (round_fraction(acc, factor.decimals, factor.rounding_mode) + addon)


def _factor_delta(factor: MathFactor, nodes_by_id: Mapping[str, MathNode]) -> Fraction | None:
    out_node = nodes_by_id.get(factor.output)
    out_val = (
        parse_exact_fraction(out_node.observed_value) if (out_node and out_node.observed_value is not None) else None
    )
    if out_val is None:
        return None
    if factor.kind in ("sum", "linear_exact"):
        return _sum_factor_delta(factor, nodes_by_id, out_val)
    if factor.kind in ("prod_round", "dual_prod_round"):
        return _prod_factor_delta(factor, nodes_by_id, out_val)
    return None


def _find_duplicate_subtotals(subtotals: Sequence[tuple[str, Fraction]], target: Fraction) -> list[str]:
    n = min(len(subtotals), 20)
    for i in range(n):
        if subtotals[i][1] == target:
            return [subtotals[i][0]]
    for i in range(n):
        for j in range(i + 1, n):
            if subtotals[i][1] + subtotals[j][1] == target:
                return [subtotals[i][0], subtotals[j][0]]
    for i in range(n):
        for j in range(i + 1, n):
            s2 = subtotals[i][1] + subtotals[j][1]
            for k in range(j + 1, n):
                if s2 + subtotals[k][1] == target:
                    return [subtotals[i][0], subtotals[j][0], subtotals[k][0]]
    for i in range(n):
        for j in range(i + 1, n):
            s2 = subtotals[i][1] + subtotals[j][1]
            for k in range(j + 1, n):
                s3 = s2 + subtotals[k][1]
                for m in range(k + 1, n):
                    if s3 + subtotals[m][1] == target:
                        return [subtotals[i][0], subtotals[j][0], subtotals[k][0], subtotals[m][0]]
    return []


def _addresses_for(
    nodes_by_id: Mapping[str, MathNode],
    node_ids: Sequence[str],
    fallback: Sequence[dict],
) -> tuple[dict, ...]:
    addrs = [dict(nodes_by_id[nid].address) for nid in node_ids if nid in nodes_by_id]
    return tuple(addrs) if addrs else tuple(dict(a) for a in fallback)


def _check_ordinal_gaps(graph: MathGraph, nodes_by_id: Mapping[str, MathNode]) -> list[PrefilterAnomaly]:
    out: list[PrefilterAnomaly] = []
    for grp in graph.sequence_groups:
        if len(grp.ordinals) < 2:
            continue
        ordered = sorted(grp.ordinals)
        missing = [x for a, b in zip(ordered, ordered[1:], strict=False) if b > a + 1 for x in range(a + 1, b)]
        if missing:
            nids = (grp.total_node,) if grp.total_node else ()
            out.append(
                PrefilterAnomaly(
                    code="ordinal_gap_detected",
                    kind="M1",
                    factor_ids=(),
                    node_ids=nids,
                    addresses=_addresses_for(nodes_by_id, nids, ()),
                    delta=None,
                    detail=f"sequence group '{grp.group_id}' missing ordinals: {missing}",
                )
            )
    return out


def _check_hidden_ratio_m3(
    graph: MathGraph,
    factor: MathFactor,
    out_val: Fraction,
    expected_sum: Fraction,
    delta: Fraction,
    nodes_by_id: Mapping[str, MathNode],
) -> list[PrefilterAnomaly]:
    if expected_sum == 0 or not graph.ratio_catalog:
        return []
    out: list[PrefilterAnomaly] = []
    pre = preimage_interval(out_val, factor.decimals, factor.rounding_mode)
    for entry in graph.ratio_catalog:
        if entry.den == 0:
            continue
        r = Fraction(entry.num, entry.den)
        mults = (
            (("add", Fraction(1) + r), ("sub", Fraction(1) - r))
            if entry.kind == "exclusive"
            else ((("mul", r),) if entry.kind in ("inclusive", "multiplier") else ())
        )
        for op, mult in mults:
            if pre.contains(round_fraction(expected_sum * mult, factor.decimals, factor.rounding_mode)):
                out.append(
                    PrefilterAnomaly(
                        code="hidden_ratio_suspected",
                        kind="M3",
                        factor_ids=(factor.factor_id,),
                        node_ids=(factor.output,),
                        addresses=_addresses_for(nodes_by_id, (factor.output,), factor.addresses),
                        delta=format_fraction(delta, factor.decimals),
                        detail=f"catalog ratio '{entry.catalog_id}' ({op} {entry.num}/{entry.den}) reconciles sum",
                    )
                )
    return out


def _check_sum_factor_anomalies(
    graph: MathGraph,
    factor: MathFactor,
    delta: Fraction,
    subtotals: Sequence[tuple[str, Fraction]],
    nodes_by_id: Mapping[str, MathNode],
) -> list[PrefilterAnomaly]:
    out_node = nodes_by_id.get(factor.output)
    out_val = parse_exact_fraction(out_node.observed_value) if out_node else None
    if out_val is None:
        return []
    expected_sum = out_val - delta
    abs_delta = abs(delta)
    out: list[PrefilterAnomaly] = []
    scaled_delta = abs_delta * (10**factor.decimals)
    if scaled_delta.denominator == 1 and scaled_delta.numerator > 0 and scaled_delta.numerator % 9 == 0:
        out.append(
            PrefilterAnomaly(
                code="transposition_mod9_suspected",
                kind="M1",
                factor_ids=(factor.factor_id,),
                node_ids=(factor.output,),
                addresses=_addresses_for(nodes_by_id, (factor.output,), factor.addresses),
                delta=format_fraction(delta, factor.decimals),
                detail=f"residual {format_fraction(delta, factor.decimals)} divisible by 9",
            )
        )
    if subtotals and delta > 0:
        matched = _find_duplicate_subtotals(subtotals, abs_delta)
        if matched:
            nids = tuple(matched) + (factor.output,)
            out.append(
                PrefilterAnomaly(
                    code="duplicate_subtotal_suspected",
                    kind="M2",
                    factor_ids=(factor.factor_id,),
                    node_ids=nids,
                    addresses=_addresses_for(nodes_by_id, nids, factor.addresses),
                    delta=format_fraction(delta, factor.decimals),
                    detail=f"residual matches page subtotal(s): {matched}",
                )
            )
    out.extend(_check_hidden_ratio_m3(graph, factor, out_val, expected_sum, delta, nodes_by_id))
    tol_k = policy_a_tolerance(factor.decimals, 1000)
    if abs_delta > tol_k and (
        abs(expected_sum / 1000 - out_val) <= tol_k or abs(expected_sum * 1000 - out_val) <= tol_k
    ):
        out.append(
            PrefilterAnomaly(
                code="scale_shift_1000_suspected",
                kind="M4",
                factor_ids=(factor.factor_id,),
                node_ids=(factor.output,),
                addresses=_addresses_for(nodes_by_id, (factor.output,), factor.addresses),
                delta=format_fraction(delta, factor.decimals),
                detail="sum matches target under 10^3 scale shift",
            )
        )
    return out


def _check_structural_hypotheses_and_observability(
    graph: MathGraph,
    nodes_by_id: Mapping[str, MathNode],
    failing_prods: Sequence[tuple[MathFactor, Fraction]],
    sum_factors: Sequence[tuple[MathFactor, Fraction]],
) -> list[PrefilterAnomaly]:
    out: list[PrefilterAnomaly] = []
    for hyp in graph.column_role_hypotheses:
        if not hyp.factors or not failing_prods:
            continue
        ok = sum(
            1
            for f in hyp.factors
            if (d := _factor_delta(f, nodes_by_id)) is not None
            and abs(d) <= policy_a_tolerance(f.decimals, f.scale_unit if f.scale_unit is not None else graph.scale_unit)
        )
        if ok == len(hyp.factors):
            out.append(
                PrefilterAnomaly(
                    code="column_role_hypothesis_match",
                    kind="M5",
                    factor_ids=tuple(f.factor_id for f in hyp.factors),
                    node_ids=(),
                    addresses=tuple(dict(a) for f in hyp.factors for a in f.addresses),
                    delta=None,
                    detail=f"alternative hypothesis '{hyp.hypothesis_id}' ({hyp.label}) satisfies all factors",
                )
            )

    if len(failing_prods) >= 2:
        for sum_f, sum_d in sum_factors:
            tol = policy_a_tolerance(
                sum_f.decimals, sum_f.scale_unit if sum_f.scale_unit is not None else graph.scale_unit
            )
            if abs(sum_d) > tol:
                continue
            members = [(pf, pd) for pf, pd in failing_prods if pf.output in sum_f.inputs]
            if len(members) >= 2:
                cancel = sum((pd for _, pd in members), Fraction(0))
                if abs(cancel) <= tol:
                    fids = (sum_f.factor_id,) + tuple(pf.factor_id for pf, _ in members)
                    nids = (sum_f.output,) + tuple(pf.output for pf, _ in members)
                    out.append(
                        PrefilterAnomaly(
                            code="low_algebraic_observability",
                            kind="M6",
                            factor_ids=fids,
                            node_ids=nids,
                            addresses=_addresses_for(nodes_by_id, nids, sum_f.addresses),
                            delta=format_fraction(cancel, sum_f.decimals),
                            detail="cancelling residuals mask errors inside aggregate sum",
                        )
                    )

    for factor in graph.factors:
        if factor.kind != "sum":
            continue
        unknown = tuple(
            nid for nid in factor.inputs if nid in nodes_by_id and nodes_by_id[nid].state in ("absent", "gap")
        )
        if len(unknown) >= 2:
            out.append(
                PrefilterAnomaly(
                    code="low_algebraic_observability",
                    kind="M7",
                    factor_ids=(factor.factor_id,),
                    node_ids=unknown,
                    addresses=_addresses_for(nodes_by_id, unknown, factor.addresses),
                    delta=None,
                    detail="multiple absent/gap terms reduce algebraic identifiability",
                )
            )
    return out


def run_prefilter(graph: MathGraph) -> tuple[PrefilterAnomaly, ...]:
    """Run Level 0 structural anomaly prefilters (M1-M7) over exact Fractions."""
    nodes_by_id = {n.node_id: n for n in graph.nodes}
    anomalies = _check_ordinal_gaps(graph, nodes_by_id)
    subtotals = [
        (ps.node_id, val) for ps in graph.page_subtotals if (val := parse_exact_fraction(ps.value)) is not None
    ]
    failing_prods: list[tuple[MathFactor, Fraction]] = []
    sum_factors: list[tuple[MathFactor, Fraction]] = []

    for factor in graph.factors:
        delta = _factor_delta(factor, nodes_by_id)
        if delta is None:
            continue
        tol = policy_a_tolerance(
            factor.decimals, factor.scale_unit if factor.scale_unit is not None else graph.scale_unit
        )
        if factor.kind in ("prod_round", "dual_prod_round") and abs(delta) > tol:
            failing_prods.append((factor, delta))
        elif factor.kind == "sum":
            sum_factors.append((factor, delta))
            if abs(delta) > tol:
                anomalies.extend(_check_sum_factor_anomalies(graph, factor, delta, subtotals, nodes_by_id))

    anomalies.extend(_check_structural_hypotheses_and_observability(graph, nodes_by_id, failing_prods, sum_factors))
    return tuple(anomalies)
