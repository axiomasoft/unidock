"""QuickXplain MUS minimization and best-first HS-Tree Unified MBD (exact Decimal costs)."""

from __future__ import annotations

import heapq
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext

from adapters.ocr.verifier.models import Assumption, Diagnosis, format_decimal


def quickxplain(
    background: Sequence[str],
    candidates: Sequence[str],
    is_consistent: Callable[[tuple[str, ...]], bool],
) -> tuple[str, ...]:
    """Return a minimal unsatisfiable subset (MUS) of `candidates` given `background`.

    Complexity: O(2k * log2(m / k) + 2k) consistency queries where k = |MUS|, m = |candidates|.
    """
    bg = tuple(background)
    cands = tuple(candidates)
    if is_consistent(bg + cands):
        return ()
    if not cands:
        return ()

    def _qx(b: tuple[str, ...], d: tuple[str, ...], c: tuple[str, ...]) -> tuple[str, ...]:
        if d and not is_consistent(b):
            return ()
        if len(c) == 1:
            return c
        mid = len(c) // 2
        c1, c2 = c[:mid], c[mid:]
        d2 = _qx(b + c1, c1, c2)
        d1 = _qx(b + d2, d2, c1)
        return d1 + d2

    return _qx(bg, (), cands)


@dataclass(frozen=True)
class AssumptionOption:
    kind: str  # "cell" | "eq"
    target_id: str
    cost: Decimal
    suggested_value: str | None = None


def _exact_softmax_weights(costs: Sequence[Decimal]) -> tuple[Decimal, ...]:
    """Compute exact normalized exp(-(c - c_min)) weights using Decimal (zero float)."""
    if not costs:
        return ()
    c_min = min(costs)
    with localcontext() as ctx:
        ctx.prec = 40
        raw: list[Decimal] = []
        for c in costs:
            diff = c_min - c
            if diff < Decimal("-80"):
                raw.append(Decimal("0"))
            else:
                raw.append(diff.exp())
        total = sum(raw, Decimal("0"))
        if total <= Decimal("0"):
            uniform = (Decimal("1") / Decimal(len(costs))).quantize(Decimal("0.0001"))
            return tuple(uniform for _ in costs)
        return tuple((r / total).quantize(Decimal("0.000001")) for r in raw)


def hs_tree_unified_mbd(
    options: Mapping[tuple[str, str], AssumptionOption],
    find_conflict: Callable[[frozenset[tuple[str, str]]], tuple[tuple[str, str], ...] | None],
    *,
    max_diagnoses: int = 5,
    max_nodes_expanded: int = 256,
) -> tuple[Diagnosis, ...]:
    """Best-first HS-Tree Unified MBD over symmetric `cell(v)` and `eq(f)` assumptions.

    Args:
        options: map `(kind, target_id)` -> `AssumptionOption` (cost = delta_NLL / OOV or lambda_author).
        find_conflict: given a set of waived assumptions, returns a conflicting core
            (minimal tuple of `(kind, target_id)` labels) or `None` if consistent.
    """
    counter = 0
    # Heap item: (total_cost, cardinality, tie_key, counter, waived_frozenset)
    heap: list[tuple[Decimal, int, tuple[tuple[str, str], ...], int, frozenset[tuple[str, str]]]] = [
        (Decimal("0"), 0, (), counter, frozenset())
    ]
    seen: set[frozenset[tuple[str, str]]] = {frozenset()}
    solutions: list[tuple[Decimal, frozenset[tuple[str, str]]]] = []
    expanded = 0

    while heap and len(solutions) < max_diagnoses and expanded < max_nodes_expanded:
        cost, _, _, _, waived = heapq.heappop(heap)
        # Skip supersets of already found minimal diagnoses.
        if any(prev.issubset(waived) for _, prev in solutions):
            continue
        expanded += 1
        conflict = find_conflict(waived)
        if conflict is None:
            solutions.append((cost, waived))
            continue
        for label in sorted(conflict):
            if label in waived or label not in options:
                continue
            nxt = waived | {label}
            if nxt in seen:
                continue
            if any(prev.issubset(nxt) for _, prev in solutions):
                continue
            seen.add(nxt)
            nxt_cost = cost + options[label].cost
            counter += 1
            heapq.heappush(heap, (nxt_cost, len(nxt), tuple(sorted(nxt)), counter, nxt))

    weights = _exact_softmax_weights([c for c, _ in solutions])
    diagnoses: list[Diagnosis] = []
    for rank, ((cost, waived), weight) in enumerate(zip(solutions, weights, strict=False), start=1):
        items = tuple(
            Assumption(
                kind=options[lbl].kind,
                target_id=options[lbl].target_id,
                cost=format_decimal(options[lbl].cost),
                suggested_value=options[lbl].suggested_value,
            )
            for lbl in sorted(waived, key=lambda pair: (options[pair].cost, pair[0], pair[1]))
        )
        diagnoses.append(
            Diagnosis(
                rank=rank,
                assumptions=items,
                total_cost=format_decimal(cost),
                posterior_weight=format_decimal(weight),
            )
        )
    return tuple(diagnoses)
