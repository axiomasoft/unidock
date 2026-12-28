"""Exact Decimal(prec=256, ROUND_HALF_UP) TableVision Gate with Omit1/Dup1 diagnostics.

Zero regex imports, zero float math, zero silent number edits.
Statuses: `EXACT` | `SOURCE_DISCREPANCY` | `WITHHELD` | `UNVERIFIED`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any

from adapters.extensions.structural import parse_decimal_exact

_QUANT_02 = Decimal("0.01")


def _d(val: Any) -> Decimal | None:
    if val is None:
        return None
    if isinstance(val, Decimal):
        return val
    return parse_decimal_exact(str(val))


def _q2(val: Decimal) -> Decimal:
    return val.quantize(_QUANT_02, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class GateDiagnostic:
    scope: str
    declared: str
    computed: str
    delta: str
    diagnosis: str  # "EXACT" | "Omit1" | "Dup1" | "UNEXPLAINED_MISMATCH"
    candidate_ref: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "declared": self.declared,
            "computed": self.computed,
            "delta": self.delta,
            "diagnosis": self.diagnosis,
            "candidate_ref": self.candidate_ref,
        }


def _find_omit1(
    diff: Decimal,
    candidates: Sequence[tuple[Decimal, dict[str, Any]]],
    tolerance: Decimal,
) -> dict[str, Any] | None:
    for val, meta in candidates:
        if abs(val - diff) <= tolerance:
            return {**meta, "amount": str(_q2(val))}
    return None


def _find_dup1(
    excess: Decimal,
    included: Sequence[tuple[Decimal, dict[str, Any]]],
    tolerance: Decimal,
) -> dict[str, Any] | None:
    for val, meta in included:
        if abs(val - excess) <= tolerance:
            return {**meta, "amount": str(_q2(val))}
    return None


def _check_cf_bf_pairs(cf_bf_pairs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    mismatches: list[dict[str, Any]] = []
    for pair in cf_bf_pairs:
        cf = _d(pair.get("carry_forward"))
        bf = _d(pair.get("brought_forward"))
        if cf is not None and bf is not None and cf != bf:
            mismatches.append(
                {
                    "left_page": pair.get("left_page"),
                    "right_page": pair.get("right_page"),
                    "carry_forward": str(_q2(cf)),
                    "brought_forward": str(_q2(bf)),
                    "delta": str(_q2(bf - cf)),
                }
            )
    return mismatches


def _index_item_amounts(
    items: Sequence[Mapping[str, Any]],
) -> tuple[list[tuple[Decimal, dict[str, Any]]], dict[str, list[tuple[Decimal, dict[str, Any]]]], Decimal]:
    included_all: list[tuple[Decimal, dict[str, Any]]] = []
    by_section: dict[str, list[tuple[Decimal, dict[str, Any]]]] = {}
    total_computed = Decimal("0")
    for it in items:
        amt = _d(it.get("total_price_curr"))
        if amt is None:
            continue
        ref = {
            "row_index": it.get("row_index"),
            "page": it.get("page"),
            "code": it.get("code"),
            "name": it.get("name"),
            "address": it.get("address"),
        }
        included_all.append((amt, ref))
        sec_id = it.get("section_id")
        if sec_id:
            by_section.setdefault(str(sec_id), []).append((amt, ref))
        total_computed += amt
    return included_all, by_section, total_computed


def _diagnose_scope(
    scope: str,
    decl: Decimal,
    comp: Decimal,
    omit_pool: Sequence[tuple[Decimal, dict[str, Any]]],
    dup_pool: Sequence[tuple[Decimal, dict[str, Any]]],
    tolerance: Decimal,
) -> tuple[GateDiagnostic, bool]:
    delta = decl - comp
    if abs(delta) <= tolerance:
        return GateDiagnostic(scope, str(_q2(decl)), str(_q2(comp)), str(_q2(delta)), "EXACT"), False
    diag_kind = "UNEXPLAINED_MISMATCH"
    cand = None
    if delta > 0:
        cand = _find_omit1(delta, omit_pool, tolerance)
        if cand is not None:
            diag_kind = "Omit1"
    elif delta < 0:
        cand = _find_dup1(-delta, dup_pool, tolerance)
        if cand is not None:
            diag_kind = "Dup1"
    return GateDiagnostic(scope, str(_q2(decl)), str(_q2(comp)), str(_q2(delta)), diag_kind, cand), True


def _select_target_total(totals: Sequence[Mapping[str, Any]]) -> tuple[str, Decimal] | None:
    for kind in ("subtotal_no_vat", "grand_total"):
        for tot in totals:
            if tot.get("kind") == kind:
                val = _d(tot.get("amount"))
                if val is not None:
                    return kind, val
    return None


def evaluate_tablevision_gate(
    est: Mapping[str, Any],
    *,
    cf_bf_pairs: Sequence[Mapping[str, Any]] = (),
    orphan_gaps: Sequence[Mapping[str, Any]] = (),
    missing_page_gaps: Sequence[Any] = (),
    excluded_candidates: Sequence[Mapping[str, Any]] = (),
    tolerance: Decimal = Decimal("0.02"),
) -> dict[str, Any]:
    """Run exact Decimal(prec=256, ROUND_HALF_UP) TableVision Gate with Omit1/Dup1 checks."""
    with localcontext() as ctx:
        ctx.prec = 256
        ctx.rounding = ROUND_HALF_UP

        items = [r for r in (est.get("items") or ()) if isinstance(r, Mapping)]
        sections = [s for s in (est.get("sections") or ()) if isinstance(s, Mapping)]
        totals = [t for t in (est.get("totals") or ()) if isinstance(t, Mapping)]
        cf_bf_mismatches = _check_cf_bf_pairs(cf_bf_pairs)
        included_all, by_section, total_computed = _index_item_amounts(items)
        omit_pool = [
            (
                val,
                {
                    "reason": exc.get("reason", "excluded_candidate"),
                    "page": exc.get("page"),
                    "row_index": exc.get("row_index"),
                    "address": exc.get("address"),
                },
            )
            for exc in excluded_candidates
            if (val := _d(exc.get("total_price_curr"))) is not None
        ]

        diagnostics: list[GateDiagnostic] = []
        checked = 0
        discrepancies = 0
        for sec in sections:
            decl = _d(sec.get("declared_subtotal"))
            if decl is None:
                continue
            checked += 1
            sec_id = str(sec.get("section_id"))
            sec_items = by_section.get(sec_id, ())
            comp = sum((v for v, _ in sec_items), Decimal("0"))
            diag, is_disc = _diagnose_scope(f"section:{sec_id}", decl, comp, omit_pool, sec_items, tolerance)
            diagnostics.append(diag)
            discrepancies += int(is_disc)

        target_total = _select_target_total(totals)
        if target_total is not None:
            t_kind, decl = target_total
            checked += 1
            diag, is_disc = _diagnose_scope(f"total:{t_kind}", decl, total_computed, omit_pool, included_all, tolerance)
            diagnostics.append(diag)
            discrepancies += int(is_disc)

        if bool(missing_page_gaps) or bool(orphan_gaps) or bool(cf_bf_mismatches):
            status = "WITHHELD"
        elif discrepancies > 0:
            status = "SOURCE_DISCREPANCY"
        elif checked > 0:
            status = "EXACT"
        else:
            status = "UNVERIFIED"

        return {
            "status": status,
            "precision": 256,
            "rounding": "ROUND_HALF_UP",
            "checked_scopes": checked,
            "computed_items_total": str(_q2(total_computed)),
            "discrepancies": discrepancies,
            "cf_bf_mismatches": cf_bf_mismatches,
            "diagnostics": [d.to_dict() for d in diagnostics],
        }
