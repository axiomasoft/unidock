"""Exact Fraction HC4-revise / AC-3 propagation and active component decomposition."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction

from adapters.ocr.verifier.models import (
    ComponentResult,
    MathFactor,
    MathGraph,
    RatInterval,
    exceeds_int64_safe_limit,
    parse_exact_fraction,
    policy_a_tolerance,
    policy_b_tolerance,
    preimage_interval,
    round_fraction,
)


def _sum_domain_and_tol(
    factor: MathFactor,
    domains: Mapping[str, RatInterval | None],
    *,
    scale_unit: int,
    policy: str,
) -> tuple[RatInterval, list[tuple[str, int]], Fraction]:
    sum_dom = RatInterval.point(Fraction(0))
    unknowns: list[tuple[str, int]] = []
    term_count = 0
    has_negative = False
    for pos, nid in enumerate(factor.inputs):
        d = domains.get(nid)
        if d is None:
            continue
        term_count += 1
        sign = factor.signs[pos] if pos < len(factor.signs) else 1
        if sign < 0 or (d.lo is not None and d.lo < 0):
            has_negative = True
        if d.as_point() is None:
            unknowns.append((nid, sign))
        sum_dom = sum_dom.add(d.neg() if sign < 0 else d)
    if factor.kind == "linear_exact":
        tol = Fraction(0)
    elif policy == "B":
        tol = policy_b_tolerance(term_count, factor.decimals, factor.rounding_mode, has_negative, scale_unit)
    else:
        tol = policy_a_tolerance(factor.decimals, scale_unit)
    return sum_dom, unknowns, tol


def _eval_prod_interval(
    factor: MathFactor,
    domains: Mapping[str, RatInterval | None],
    const_prod: Fraction,
    addon_dom: RatInterval,
    out_dom: RatInterval,
    tol: Fraction,
) -> bool:
    prod = RatInterval.point(const_prod)
    for nid in factor.inputs:
        d = domains.get(nid)
        if d is None:
            return True
        prod = prod.mul(d)
    lhs = prod.add(addon_dom)
    out_pt = out_dom.as_point()
    target = (
        preimage_interval(out_pt, factor.decimals, factor.rounding_mode).expand(tol)
        if out_pt is not None
        else out_dom.expand(tol)
    )
    return not lhs.intersect(target).is_empty()


def _collect_point_inputs(
    factor: MathFactor,
    domains: Mapping[str, RatInterval | None],
) -> tuple[bool, bool, list[Fraction]]:
    """Return `(has_missing_domain, all_points, points)` for factor inputs."""
    pts: list[Fraction] = []
    for nid in factor.inputs:
        d = domains.get(nid)
        if d is None:
            return True, False, []
        pt = d.as_point()
        if pt is None:
            return False, False, []
        pts.append(pt)
    return False, True, pts


def _eval_prod_consistent(
    factor: MathFactor,
    domains: Mapping[str, RatInterval | None],
    const_prod: Fraction,
    addon_dom: RatInterval,
    out_dom: RatInterval,
    tol: Fraction,
) -> bool:
    out_pt, addon_pt = out_dom.as_point(), addon_dom.as_point()
    if out_pt is not None and addon_pt is not None:
        missing, all_pt, pts = _collect_point_inputs(factor, domains)
        if missing:
            return True
        if all_pt:
            acc = const_prod
            for pt in pts:
                acc *= pt
            exp = round_fraction(acc, factor.decimals, factor.rounding_mode) + addon_pt
            if abs(exp - out_pt) <= tol:
                return True
            if tol == 0:
                return False
            return preimage_interval(out_pt, factor.decimals, factor.rounding_mode).expand(tol).contains(acc + addon_pt)
    return _eval_prod_interval(factor, domains, const_prod, addon_dom, out_dom, tol)


def _eval_dual_prod_consistent(
    factor: MathFactor,
    domains: Mapping[str, RatInterval | None],
    const_prod: Fraction,
    addon_dom: RatInterval,
    out_dom: RatInterval,
    tol: Fraction,
) -> bool:
    out_pt, addon_pt = out_dom.as_point(), addon_dom.as_point()
    if out_pt is not None and addon_pt is not None:
        missing, all_pt, pts = _collect_point_inputs(factor, domains)
        if missing:
            return True
        if all_pt:
            prod_a = const_prod
            for pt in pts:
                prod_a *= pt
            if abs(round_fraction(prod_a, factor.decimals, factor.rounding_mode) + addon_pt - out_pt) <= tol:
                return True
            if len(pts) >= 2 and const_prod != 0:
                unit_scaled = round_fraction(pts[1] * const_prod, factor.decimals, factor.rounding_mode)
                prod_b = pts[0] * unit_scaled
                for pt in pts[2:]:
                    prod_b *= pt
                return abs(round_fraction(prod_b, factor.decimals, factor.rounding_mode) + addon_pt - out_pt) <= tol
            return False
    return _eval_prod_interval(factor, domains, const_prod, addon_dom, out_dom, tol)


def _eval_ratio_consistent(
    factor: MathFactor,
    domains: Mapping[str, RatInterval | None],
    out_dom: RatInterval,
    tol: Fraction,
) -> bool:
    if factor.ratio is None or factor.ratio[1] == 0 or not factor.inputs:
        return True
    ratio = Fraction(factor.ratio[0], factor.ratio[1])
    inp_dom = domains.get(factor.inputs[0])
    if inp_dom is None:
        return True
    inp_pt, out_pt = inp_dom.as_point(), out_dom.as_point()
    if inp_pt is not None and out_pt is not None:
        return abs(round_fraction(inp_pt * ratio, factor.decimals, factor.rounding_mode) - out_pt) <= tol
    scaled = inp_dom.scale(ratio)
    target = (
        preimage_interval(out_pt, factor.decimals, factor.rounding_mode).expand(tol)
        if out_pt is not None
        else out_dom.expand(tol)
    )
    return not scaled.intersect(target).is_empty()


def eval_factor_consistent(
    factor: MathFactor,
    domains: Mapping[str, RatInterval | None],
    *,
    default_scale: int = 1,
    override_policy: str | None = None,
) -> bool:
    """Return True iff `factor` is satisfiable under the given exact rational domains."""
    out_dom = domains.get(factor.output)
    if out_dom is None:
        return True
    scale_unit = factor.scale_unit if factor.scale_unit is not None else default_scale
    policy = override_policy if override_policy is not None else factor.sum_policy
    if factor.kind in ("sum", "linear_exact"):
        sum_dom, _, tol = _sum_domain_and_tol(factor, domains, scale_unit=scale_unit, policy=policy)
        return not sum_dom.intersect(out_dom.expand(tol)).is_empty()

    const_prod = Fraction(1)
    for cf in factor.const_factors:
        val = parse_exact_fraction(cf)
        if val is None:
            return True
        const_prod *= val
    addon_dom = domains.get(factor.addon_node) if factor.addon_node is not None else RatInterval.point(Fraction(0))
    addon_dom = RatInterval.point(Fraction(0)) if addon_dom is None else addon_dom
    tol = policy_a_tolerance(factor.decimals, scale_unit)

    if factor.kind == "prod_round":
        return _eval_prod_consistent(factor, domains, const_prod, addon_dom, out_dom, tol)
    if factor.kind == "dual_prod_round":
        return _eval_dual_prod_consistent(factor, domains, const_prod, addon_dom, out_dom, tol)
    if factor.kind == "ratio_round":
        return _eval_ratio_consistent(factor, domains, out_dom, tol)
    return True


def _tighten_single_unknown(
    factor: MathFactor,
    domains: dict[str, RatInterval | None],
    u_id: str,
    u_sign: int,
    expanded_out: RatInterval,
) -> tuple[bool, list[str]]:
    rest = RatInterval.point(Fraction(0))
    for pos, nid in enumerate(factor.inputs):
        if nid == u_id:
            continue
        d = domains.get(nid)
        if d is None:
            continue
        sign = factor.signs[pos] if pos < len(factor.signs) else 1
        rest = rest.add(d.neg() if sign < 0 else d)
    diff = expanded_out.sub(rest)
    cand = diff.neg() if u_sign < 0 else diff
    cur = domains.get(u_id)
    if cur is None:
        return True, []
    narrowed = cur.intersect(cand)
    if narrowed.is_empty():
        return False, []
    if narrowed != cur:
        domains[u_id] = narrowed
        return True, [u_id]
    return True, []


def _tighten_factor(
    factor: MathFactor,
    domains: dict[str, RatInterval | None],
    *,
    default_scale: int,
) -> tuple[bool, list[str]]:
    if factor.kind not in ("sum", "linear_exact"):
        return eval_factor_consistent(factor, domains, default_scale=default_scale), []
    out_dom = domains.get(factor.output)
    if out_dom is None:
        return True, []
    scale_unit = factor.scale_unit if factor.scale_unit is not None else default_scale
    sum_dom, unknowns, tol = _sum_domain_and_tol(factor, domains, scale_unit=scale_unit, policy=factor.sum_policy)
    expanded_out = out_dom.expand(tol)
    if sum_dom.intersect(expanded_out).is_empty():
        return False, []
    if out_dom.as_point() is None:
        new_out = out_dom.intersect(sum_dom.expand(tol))
        if new_out.is_empty():
            return False, []
        if new_out != out_dom:
            domains[factor.output] = new_out
            return True, [factor.output]
        return True, []
    if len(unknowns) == 1:
        u_id, u_sign = unknowns[0]
        return _tighten_single_unknown(factor, domains, u_id, u_sign, expanded_out)
    return True, []


@dataclass(frozen=True)
class Hc4Result:
    components: tuple[ComponentResult, ...]
    domains: dict[str, RatInterval | None]
    requires_int64_fallback: bool
    requires_audit_nodes: tuple[str, ...]
    failing_factor_ids: tuple[str, ...]


def _init_hc4_domains(
    graph: MathGraph,
    override_domains: Mapping[str, RatInterval | None] | None,
) -> tuple[dict[str, RatInterval | None], bool, list[str]]:
    domains: dict[str, RatInterval | None] = {}
    requires_int64_fallback = False
    requires_audit_nodes: list[str] = []
    for node in graph.nodes:
        domains[node.node_id] = (
            override_domains[node.node_id]
            if (override_domains is not None and node.node_id in override_domains)
            else node.initial_domain()
        )
        if node.state == "gap" or node.requires_audit:
            requires_audit_nodes.append(node.node_id)
        if node.observed_value is not None:
            val = parse_exact_fraction(node.observed_value)
            if val is not None and exceeds_int64_safe_limit(val, node.decimals):
                requires_int64_fallback = True
    return domains, requires_int64_fallback, requires_audit_nodes


def _propagate_worklist(
    factors: Sequence[MathFactor],
    domains: dict[str, RatInterval | None],
    node_to_factors: Mapping[str, list[int]],
    default_scale: int,
) -> list[bool]:
    queue: deque[int] = deque(range(len(factors)))
    in_queue = [True] * len(factors)
    failed = [False] * len(factors)
    max_pops = max(64, len(factors) * 8)
    pops = 0
    while queue and pops < max_pops:
        f_idx = queue.popleft()
        in_queue[f_idx] = False
        pops += 1
        ok, changed = _tighten_factor(factors[f_idx], domains, default_scale=default_scale)
        if not ok:
            failed[f_idx] = True
            continue
        for nid in changed:
            for adj in node_to_factors.get(nid, ()):
                if not in_queue[adj] and not failed[adj]:
                    in_queue[adj] = True
                    queue.append(adj)
    return failed


def _decompose_components(
    factors: Sequence[MathFactor],
    domains: Mapping[str, RatInterval | None],
    node_to_factors: Mapping[str, list[int]],
    failed: Sequence[bool],
    default_scale: int,
) -> tuple[list[ComponentResult], list[str]]:
    visited = [False] * len(factors)
    components: list[ComponentResult] = []
    all_failing: list[str] = []
    for start in range(len(factors)):
        if visited[start]:
            continue
        visited[start] = True
        bfs: deque[int] = deque([start])
        comp_f: list[int] = []
        comp_n: set[str] = set()
        while bfs:
            fi = bfs.popleft()
            comp_f.append(fi)
            f = factors[fi]
            for nid in (*f.inputs, f.output) + ((f.addon_node,) if f.addon_node else ()):
                if nid in domains and nid not in comp_n:
                    comp_n.add(nid)
                    for nf in node_to_factors.get(nid, ()):
                        if not visited[nf]:
                            visited[nf] = True
                            bfs.append(nf)
        failing_indices = [
            fi
            for fi in comp_f
            if failed[fi] or not eval_factor_consistent(factors[fi], domains, default_scale=default_scale)
        ]
        if not failing_indices:
            status = "consistent"
        else:
            all_ok_b = all(
                factors[fi].kind == "sum"
                and eval_factor_consistent(factors[fi], domains, default_scale=default_scale, override_policy="B")
                for fi in failing_indices
            )
            status = "rounding_policy_gap" if all_ok_b else "active_inconsistent"
        mus = sorted(factors[fi].factor_id for fi in failing_indices)
        all_failing.extend(mus)
        components.append(
            ComponentResult(
                component_id=f"c{len(components)}",
                status=status,
                node_ids=tuple(sorted(comp_n)),
                factor_ids=tuple(sorted(factors[fi].factor_id for fi in comp_f)),
                mus_factors=tuple(mus),
            )
        )
    return components, all_failing


def run_hc4(
    graph: MathGraph,
    *,
    active_factors: Sequence[MathFactor] | None = None,
    override_domains: Mapping[str, RatInterval | None] | None = None,
) -> Hc4Result:
    """Run worklist HC4-revise and decompose the factor hypergraph into connected components."""
    domains, requires_int64_fallback, requires_audit_nodes = _init_hc4_domains(graph, override_domains)
    factors = list(active_factors) if active_factors is not None else list(graph.factors)
    node_to_factors: dict[str, list[int]] = {}
    for idx, f in enumerate(factors):
        for nid in (*f.inputs, f.output) + ((f.addon_node,) if f.addon_node else ()):
            if nid in domains:
                node_to_factors.setdefault(nid, []).append(idx)
    failed = _propagate_worklist(factors, domains, node_to_factors, graph.scale_unit)
    components, all_failing = _decompose_components(factors, domains, node_to_factors, failed, graph.scale_unit)
    return Hc4Result(
        components=tuple(components),
        domains=domains,
        requires_int64_fallback=requires_int64_fallback,
        requires_audit_nodes=tuple(sorted(set(requires_audit_nodes))),
        failing_factor_ids=tuple(sorted(set(all_failing))),
    )
