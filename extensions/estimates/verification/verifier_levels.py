"""Level-1 row and Level-2 section verification helpers for `verifier`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from adapters.extensions.structural import parse_decimal_exact

from extensions.estimates.verification.arithmetic import check_dual_rounding_equation
from extensions.estimates.verification.models import (
    ZERO,
    VerificationDiagnostic,
    collect_equipment_addon,
    collect_item_factors,
    round_money,
)


def _verify_single_item_row(
    it: Mapping[str, Any],
    *,
    est_id: str,
    total_dec: Decimal | None,
    is_deductible: bool,
    eff_line_tol_rub: Decimal,
    line_tol_pct: Decimal,
    canonical_unit_aliases: Mapping[str, Sequence[str]] | None,
    diagnostics: list[VerificationDiagnostic],
    conflicts: list[dict[str, Any]],
) -> None:
    qty_raw = it.get("quantity") if it.get("quantity") is not None else it.get("qty")
    price_raw = it.get("unit_price_curr") if it.get("unit_price_curr") is not None else it.get("price")
    qty_dec = parse_decimal_exact(str(qty_raw)) if qty_raw is not None else None
    price_dec = parse_decimal_exact(str(price_raw)) if price_raw is not None else None
    if qty_dec is None or price_dec is None or total_dec is None:
        return

    total_base_dec = (
        parse_decimal_exact(str(it["total_price_base"])) if it.get("total_price_base") is not None else None
    )
    idx_dec = parse_decimal_exact(str(it["index_value"])) if it.get("index_value") is not None else None
    indexed_exp = (total_base_dec * idx_dec) if (total_base_dec is not None and idx_dec is not None) else None
    target_total = (
        abs(total_dec) if (is_deductible and qty_dec > ZERO and price_dec > ZERO and total_dec > ZERO) else total_dec
    )
    addon = collect_equipment_addon(it)
    res = check_dual_rounding_equation(
        qty_dec,
        price_dec,
        target_total,
        factors=collect_item_factors(it),
        unit=it.get("unit"),
        line_tolerance_rub=eff_line_tol_rub,
        line_tolerance_pct=line_tol_pct,
        extra_addon=addon,
        indexed_expected=indexed_exp,
        allow_direct_without_addon=addon is not None,
        canonical_unit_aliases=canonical_unit_aliases,
    )
    ridx = it.get("row_index", it.get("row"))
    row_int = ridx if isinstance(ridx, int) else None
    if res["unit_multiplier_mismatch"]:
        diagnostics.append(
            VerificationDiagnostic(
                "unit_multiplier_mismatch",
                1,
                "warning",
                f"Позиция {ridx}: кратность единицы измерения '{it.get('unit')}' не учтена в количестве.",
                non_reaskable=True,
                row_index=row_int,
                expected=res["expected"],
                actual=res["actual"],
                delta=res["delta"],
            )
        )
    elif not res["matched"]:
        diagnostics.append(
            VerificationDiagnostic(
                "row_product_mismatch",
                1,
                "error",
                f"Позиция {ridx}: ожидалось {res['expected']}, напечатано {res['actual']}.",
                non_reaskable=False,
                row_index=row_int,
                expected=res["expected"],
                actual=res["actual"],
                delta=res["delta"],
            )
        )
        conflicts.append(
            {
                "kind": "row_product_mismatch",
                "estimate_id": est_id,
                "page": it.get("page"),
                "row": it.get("row"),
                "expected": res["expected"],
                "actual": res["actual"],
                "address": it.get("address"),
            }
        )


def _verify_level1_rows(
    items: Sequence[Mapping[str, Any]],
    *,
    est_id: str,
    eff_line_tol_rub: Decimal,
    line_tol_pct: Decimal,
    canonical_unit_aliases: Mapping[str, Sequence[str]] | None,
    diagnostics: list[VerificationDiagnostic],
    conflicts: list[dict[str, Any]],
) -> tuple[Decimal, bool, dict[str, Decimal], dict[str, int]]:
    item_sum = ZERO
    has_priced_item = False
    section_sums: dict[str, Decimal] = {}
    section_counts: dict[str, int] = {}

    for it in items:
        if it.get("row_type", "item") != "item":
            continue
        total_raw = it.get("total_price_curr") if it.get("total_price_curr") is not None else it.get("total")
        total_dec = parse_decimal_exact(str(total_raw)) if total_raw is not None else None
        is_deductible = bool(it.get("is_deductible", False))
        if total_dec is not None:
            has_priced_item = True
            signed_total = -abs(total_dec) if is_deductible and total_dec > ZERO else total_dec
            rounded = round_money(signed_total)
            item_sum += rounded
            sec_id = it.get("section_id")
            if isinstance(sec_id, str) and sec_id:
                section_sums[sec_id] = section_sums.get(sec_id, ZERO) + rounded
                section_counts[sec_id] = section_counts.get(sec_id, 0) + 1
        _verify_single_item_row(
            it,
            est_id=est_id,
            total_dec=total_dec,
            is_deductible=is_deductible,
            eff_line_tol_rub=eff_line_tol_rub,
            line_tol_pct=line_tol_pct,
            canonical_unit_aliases=canonical_unit_aliases,
            diagnostics=diagnostics,
            conflicts=conflicts,
        )

    return item_sum, has_priced_item, section_sums, section_counts


def _verify_level2_sections(
    sections: Sequence[Mapping[str, Any]],
    *,
    est_id: str,
    section_sums: Mapping[str, Decimal],
    section_counts: Mapping[str, int],
    section_tol_pct: Decimal,
    sum_policy: str,
    diagnostics: list[VerificationDiagnostic],
    conflicts: list[dict[str, Any]],
) -> dict[str, str]:
    children_by_parent: dict[str, list[str]] = {}
    for sec in sections:
        sid = str(sec.get("section_id", ""))
        pid = sec.get("parent_id")
        if isinstance(pid, str) and pid:
            children_by_parent.setdefault(pid, []).append(sid)

    memo: dict[str, tuple[Decimal, int]] = {}

    def rollup_section(sid: str, active: set[str]) -> tuple[Decimal, int]:
        if sid in memo:
            return memo[sid]
        if sid in active:
            return ZERO, 0
        active.add(sid)
        total_val = section_sums.get(sid, ZERO)
        total_cnt = section_counts.get(sid, 0)
        for child_id in children_by_parent.get(sid, ()):
            c_val, c_cnt = rollup_section(child_id, active)
            total_val += c_val
            total_cnt += c_cnt
        active.remove(sid)
        memo[sid] = (total_val, total_cnt)
        return total_val, total_cnt

    section_computed: dict[str, str] = {}
    for sec in sections:
        sec_id = str(sec.get("section_id", ""))
        raw_comp, total_cnt = rollup_section(sec_id, set())
        comp = round_money(raw_comp)
        section_computed[sec_id] = str(comp)
        decl_raw = sec.get("declared_subtotal")
        decl_dec = parse_decimal_exact(str(decl_raw)) if decl_raw is not None else None
        if decl_dec is not None and total_cnt > 0:
            decl_r = round_money(decl_dec)
            base_tol = Decimal("0.01") * (total_cnt // 2) if sum_policy == "B" else ZERO
            sec_tol = max(base_tol, abs(decl_r) * section_tol_pct) if section_tol_pct > ZERO else base_tol
            if abs(comp - decl_r) > sec_tol:
                diagnostics.append(
                    VerificationDiagnostic(
                        code="section_subtotal_mismatch",
                        level=2,
                        severity="error",
                        message=f"Раздел '{sec.get('title', sec_id)}': сумма позиций {comp} != итог раздела {decl_r}.",
                        non_reaskable=False,
                        expected=str(comp),
                        actual=str(decl_r),
                        delta=str(decl_r - comp),
                    )
                )
                conflicts.append(
                    {
                        "kind": "section_subtotal_mismatch",
                        "estimate_id": est_id,
                        "section_id": sec_id,
                        "expected_sum": str(comp),
                        "declared_subtotal": str(decl_r),
                    }
                )

    return section_computed
