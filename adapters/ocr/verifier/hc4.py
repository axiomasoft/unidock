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
        sum_dom = RatInterval.point(Fraction(0))
        term_count = 0
        has_negative = False
        for pos, nid in enumerate(factor.inputs):
            d = domains.get(nid)
            if d is None:
                continue
            term_count += 1
            sign = factor.signs[pos] if pos < len(factor.signs) else 1
            if sign < 0:
                has_negative = True
                sum_dom = sum_dom.add(d.neg())
            else:
                if d.lo is not None and d.lo < 0:
                    has_negative = True
                sum_dom = sum_dom.add(d)
        if factor.kind == "linear_exact":
            tol = Fraction(0)
        elif policy == "B":
            tol = policy_b_tolerance(term_count, factor.decimals, factor.rounding_mode, has_negative, scale_unit)
        else:
            tol = policy_a_tolerance(factor.decimals, scale_unit)
        return not sum_dom.intersect(out_dom.expand(tol)).is_empty()

    const_prod = Fraction(1)
    for cf in factor.const_factors:
        val = parse_exact_fraction(cf)
        if val is None:
            return True
        const_prod *= val

    addon_dom = domains.get(factor.addon_node) if factor.addon_node is not None else RatInterval.point(Fraction(0))
    if addon_dom is None:
        addon_dom = RatInterval.point(Fraction(0))
    tol = policy_a_tolerance(factor.decimals, scale_unit)

    if factor.kind == "prod_round":
        out_pt = out_dom.as_point()
        addon_pt = addon_dom.as_point()
        if out_pt is not None and addon_pt is not None:
            acc = const_prod
            all_pt = True
            for nid in factor.inputs:
                d = domains.get(nid)
                if d is None:
                    return True
                pt = d.as_point()
                if pt is None:
                    all_pt = False
                    break
                acc *= pt
            if all_pt:
                exp = round_fraction(acc, factor.decimals, factor.rounding_mode) + addon_pt
                if abs(exp - out_pt) <= tol:
                    return True
                if tol == 0:
                    return False
                return preimage_interval(out_pt, factor.decimals, factor.rounding_mode).expand(tol).contains(acc + addon_pt)
        prod = RatInterval.point(const_prod)
        for nid in factor.inputs:
            d = domains.get(nid)
            if d is None:
                return True
            prod = prod.mul(d)
        lhs = prod.add(addon_dom)
        target = preimage_interval(out_pt, factor.decimals, factor.rounding_mode).expand(tol) if out_pt is not None else out_dom.expand(tol)
        return not lhs.intersect(target).is_empty()

    if factor.kind == "dual_prod_round":
        out_pt = out_dom.as_point()
        addon_pt = addon_dom.as_point()
        pts: list[Fraction] = []
        all_pt = out_pt is not None and addon_pt is not None
        if all_pt:
            for nid in factor.inputs:
                d = domains.get(nid)
                if d is None:
                    return True
                pt = d.as_point()
                if pt is None:
                    all_pt = False
                    break
                pts.append(pt)
        if all_pt and out_pt is not None and addon_pt is not None:
            prod_a = const_prod
            for pt in pts:
                prod_a *= pt
            var_a = round_fraction(prod_a, factor.decimals, factor.rounding_mode) + addon_pt
            if abs(var_a - out_pt) <= tol:
                return True
            if len(pts) >= 2 and const_prod != 0:
                unit_scaled = round_fraction(pts[1] * const_prod, factor.decimals, factor.rounding_mode)
                prod_b = pts[0] * unit_scaled
                for pt in pts[2:]:
                    prod_b *= pt
                var_b = round_fraction(prod_b, factor.decimals, factor.rounding_mode) + addon_pt
                if abs(var_b - out_pt) <= tol:
                    return True
            return False
        prod = RatInterval.point(const_prod)
        for nid in factor.inputs:
            d = domains.get(nid)
            if d is None:
                return True
            prod = prod.mul(d)
        lhs = prod.add(addon_dom)
        target = preimage_interval(out_pt, factor.decimals, factor.rounding_mode).expand(tol) if out_pt is not None else out_dom.expand(tol)
        return not lhs.intersect(target).is_empty()

    if factor.kind == "ratio_round":
        if factor.ratio is None or factor.ratio[1] == 0 or not factor.inputs:
            return True
        ratio = Fraction(factor.ratio[0], factor.ratio[1])
        inp_dom = domains.get(factor.inputs[0])
        if inp_dom is None:
            return True
        inp_pt = inp_dom.as_point()
        out_pt = out_dom.as_point()
        if inp_pt is not None and out_pt is not None:
            exp = round_fraction(inp_pt * ratio, factor.decimals, factor.rounding_mode)
            return abs(exp - out_pt) <= tol
        scaled = inp_dom.scale(ratio)
        target = preimage_interval(out_pt, factor.decimals, factor.rounding_mode).expand(tol) if out_pt is not None else out_dom.expand(tol)
        return not scaled.intersect(target).is_empty()

    return True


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
    elif factor.sum_policy == "B":
        tol = policy_b_tolerance(term_count, factor.decimals, factor.rounding_mode, has_negative, scale_unit)
    else:
        tol = policy_a_tolerance(factor.decimals, scale_unit)
    expanded_out = out_dom.expand(tol)
    if sum_dom.intersect(expanded_out).is_empty():
        return False, []
    changed: list[str] = []
    if out_dom.as_point() is None:
        new_out = out_dom.intersect(sum_dom.expand(tol))
        if new_out.is_empty():
            return False, []
        if new_out != out_dom:
            domains[factor.output] = new_out
            changed.append(factor.output)
    elif len(unknowns) == 1:
        u_id, u_sign = unknowns[0]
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
        if cur is not None:
            narrowed = cur.intersect(cand)
            if narrowed.is_empty():
                return False, []
            if narrowed != cur:
                domains[u_id] = narrowed
                changed.append(u_id)
    return True, changed


@dataclass(frozen=True)
class Hc4Result:
    components: tuple[ComponentResult, ...]
    domains: dict[str, RatInterval | None]
    requires_int64_fallback: bool
    requires_audit_nodes: tuple[str, ...]
    failing_factor_ids: tuple[str, ...]


def run_hc4(
    graph: MathGraph,
    *,
    active_factors: Sequence[MathFactor] | None = None,
    override_domains: Mapping[str, RatInterval | None] | None = None,
) -> Hc4Result:
    """Run worklist HC4-revise and decompose the factor hypergraph into connected components."""
    domains: dict[str, RatInterval | None] = {}
    requires_int64_fallback = False
    requires_audit_nodes: list[str] = []

    for node in graph.nodes:
        if override_domains is not None and node.node_id in override_domains:
            dom = override_domains[node.node_id]
        else:
            dom = node.initial_domain()
        domains[node.node_id] = dom
        if node.state == "gap" or node.requires_audit:
            requires_audit_nodes.append(node.node_id)
        if node.observed_value is not None:
            val = parse_exact_fraction(node.observed_value)
            if val is not None and exceeds_int64_safe_limit(val, node.decimals):
                requires_int64_fallback = True

    factors = list(active_factors) if active_factors is not None else list(graph.factors)
    node_to_factors: dict[str, list[int]] = {}
    for idx, f in enumerate(factors):
        for nid in (*f.inputs, f.output) + ((f.addon_node,) if f.addon_node else ()):
            if nid in domains:
                node_to_factors.setdefault(nid, []).append(idx)

    queue: deque[int] = deque(range(len(factors)))
    in_queue = [True] * len(factors)
    failed = [False] * len(factors)
    max_pops = max(64, len(factors) * 8)
    pops = 0

    while queue:
        f_idx = queue.popleft()
        in_queue[f_idx] = False
        pops += 1
        if pops > max_pops:
            break
        ok, changed = _tighten_factor(factors[f_idx], domains, default_scale=graph.scale_unit)
        if not ok:
            failed[f_idx] = True
            continue
        for nid in changed:
            for adj in node_to_factors.get(nid, ()):
                if not in_queue[adj] and not failed[adj]:
                    in_queue[adj] = True
                    queue.append(adj)

    visited = [False] * len(factors)
    components: list[ComponentResult] = []
    all_failing: list[str] = []
    comp_id = 0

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
            fi for fi in comp_f
            if failed[fi] or not eval_factor_consistent(factors[fi], domains, default_scale=graph.scale_unit)
        ]
        if not failing_indices:
            status = "consistent"
        else:
            all_ok_b = all(
                factors[fi].kind == "sum"
                and eval_factor_consistent(factors[fi], domains, default_scale=graph.scale_unit, override_policy="B")
                for fi in failing_indices
            )
            status = "rounding_policy_gap" if all_ok_b else "active_inconsistent"

        mus = sorted(factors[fi].factor_id for fi in failing_indices)
        all_failing.extend(mus)
        components.append(ComponentResult(
            component_id=f"c{comp_id}",
            status=status,
            node_ids=tuple(sorted(comp_n)),
            factor_ids=tuple(sorted(factors[fi].factor_id for fi in comp_f)),
            mus_factors=tuple(mus),
        ))
        comp_id += 1

    return Hc4Result(
        components=tuple(components),
        domains=domains,
        requires_int64_fallback=requires_int64_fallback,
        requires_audit_nodes=tuple(sorted(set(requires_audit_nodes))),
        failing_factor_ids=tuple(sorted(set(all_failing))),
    )
