"""4-level exact Decimal verifier orchestrator for estimates ("estimate as printed")."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from adapters.extensions.structural import parse_decimal_exact
from adapters.ocr.verifier import verify_math_graph

from extensions.estimates.verification.arithmetic import check_dual_rounding_equation
from extensions.estimates.verification.audit_rules import (
    verify_cost_coverage,
    verify_nmck,
    verify_regulatory_2026,
)
from extensions.estimates.verification.graph_compiler import compile_estimate_to_math_graph
from extensions.estimates.verification.ks_acts import verify_ks2_against_lsr, verify_ks3
from extensions.estimates.verification.models import (
    ZERO,
    VerificationDiagnostic,
    detect_whole_ruble_mode,
    round_money,
)
from extensions.estimates.verification.nr_sp_usn import (
    verify_item_cost_breakdown,
    verify_item_nr_sp,
    verify_position_sequence,
    verify_usn_compensation,
)
from extensions.estimates.verification.rules_registry import (
    VerificationContext,
    VerificationPolicy,
    VerificationRule,
    VerificationRuleRegistry,
)
from extensions.estimates.verification.taxes import verify_tax_totals
from extensions.estimates.verification.triage import build_repair_targets, triage_discrepancies
from extensions.estimates.verification.vor import verify_vor


def default_verification_registry() -> VerificationRuleRegistry:
    """Build default typed rule registry across Levels 1-4."""
    return VerificationRuleRegistry(
        rules=(
            VerificationRule("nr_sp_dual_rounding", 1, lambda c: verify_item_nr_sp(c.estimate.get("items", ()), c.policy)),
            VerificationRule("item_cost_breakdown", 1, lambda c: verify_item_cost_breakdown(c.estimate.get("items", ()), c.policy)),
            VerificationRule("position_sequence", 2, lambda c: verify_position_sequence(c.estimate.get("items", ()))[0]),
            VerificationRule(
                "usn_input_vat_compensation",
                3,
                lambda c: verify_usn_compensation(
                    c.estimate.get("totals", ()), c.estimate.get("passport") or {}, c.policy, c.tax_regime
                ),
            ),
            VerificationRule(
                "cost_coverage",
                3,
                lambda c: verify_cost_coverage(
                    c.estimate.get("items", ()), c.estimate.get("totals", ()), c.item_sum, c.policy
                ) if c.has_priced_item else [],
            ),
            VerificationRule(
                "nmck_limit",
                4,
                lambda c: verify_nmck(c.estimate, c.auth_total, c.policy, nmck_limit=c.nmck_limit),
            ),
            VerificationRule(
                "regulatory_2026",
                4,
                lambda c: verify_regulatory_2026(
                    c.estimate, c.estimate.get("items", ()), c.estimate.get("passport") or {}, c.tax_regime, c.policy
                ),
            ),
        )
    )


def _collect_item_factors(item: Mapping[str, Any]) -> list[Decimal]:
    factors: list[Decimal] = []
    attrs = item.get("attributes")
    if isinstance(attrs, Mapping):
        for mod in attrs.get("modifiers", ()):
            if isinstance(mod, Mapping) and mod.get("value") is not None:
                val = parse_decimal_exact(str(mod["value"]))
                if val is not None:
                    factors.append(val)
    return factors


def _collect_equipment_addon(item: Mapping[str, Any]) -> Decimal | None:
    attrs = item.get("attributes")
    if not isinstance(attrs, Mapping):
        return None
    t_raw = attrs.get("equipment_transport_cost")
    z_raw = attrs.get("equipment_zsr_cost")
    if t_raw is None and z_raw is None:
        return None
    t_val = parse_decimal_exact(str(t_raw)) if t_raw is not None else ZERO
    z_val = parse_decimal_exact(str(z_raw)) if z_raw is not None else ZERO
    return (t_val or ZERO) + (z_val or ZERO)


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
        ridx = it.get("row_index", it.get("row"))
        total_raw = it.get("total_price_curr") if it.get("total_price_curr") is not None else it.get("total")
        total_dec = parse_decimal_exact(str(total_raw)) if total_raw is not None else None
        is_deductible = bool(it.get("is_deductible", False))
        if total_dec is not None:
            has_priced_item = True
            signed_total = -abs(total_dec) if is_deductible and total_dec > ZERO else total_dec
            item_sum += round_money(signed_total)
            sec_id = it.get("section_id")
            if isinstance(sec_id, str) and sec_id:
                section_sums[sec_id] = section_sums.get(sec_id, ZERO) + round_money(signed_total)
                section_counts[sec_id] = section_counts.get(sec_id, 0) + 1

        qty_raw = it.get("quantity") if it.get("quantity") is not None else it.get("qty")
        qty_dec = parse_decimal_exact(str(qty_raw)) if qty_raw is not None else None
        price_raw = it.get("unit_price_curr") if it.get("unit_price_curr") is not None else it.get("price")
        price_dec = parse_decimal_exact(str(price_raw)) if price_raw is not None else None
        total_base_dec = (
            parse_decimal_exact(str(it["total_price_base"])) if it.get("total_price_base") is not None else None
        )
        idx_dec = parse_decimal_exact(str(it["index_value"])) if it.get("index_value") is not None else None
        indexed_exp = (total_base_dec * idx_dec) if (total_base_dec is not None and idx_dec is not None) else None

        if qty_dec is not None and price_dec is not None and total_dec is not None:
            target_total = (
                abs(total_dec) if (is_deductible and qty_dec > ZERO and price_dec > ZERO and total_dec > ZERO) else total_dec
            )
            factors = _collect_item_factors(it)
            addon = _collect_equipment_addon(it)
            res = check_dual_rounding_equation(
                qty_dec,
                price_dec,
                target_total,
                factors=factors,
                unit=it.get("unit"),
                line_tolerance_rub=eff_line_tol_rub,
                line_tolerance_pct=line_tol_pct,
                extra_addon=addon,
                indexed_expected=indexed_exp,
                allow_direct_without_addon=addon is not None,
                canonical_unit_aliases=canonical_unit_aliases,
            )
            if res["unit_multiplier_mismatch"]:
                diagnostics.append(
                    VerificationDiagnostic(
                        code="unit_multiplier_mismatch",
                        level=1,
                        severity="warning",
                        message=f"Позиция {ridx}: кратность единицы измерения '{it.get('unit')}' не учтена в количестве.",
                        non_reaskable=True,
                        row_index=ridx if isinstance(ridx, int) else None,
                        expected=res["expected"],
                        actual=res["actual"],
                        delta=res["delta"],
                    )
                )
            elif not res["matched"]:
                diagnostics.append(
                    VerificationDiagnostic(
                        code="row_product_mismatch",
                        level=1,
                        severity="error",
                        message=f"Позиция {ridx}: ожидалось {res['expected']}, напечатано {res['actual']}.",
                        non_reaskable=False,
                        row_index=ridx if isinstance(ridx, int) else None,
                        expected=res["expected"],
                        actual=res["actual"],
                        delta=res["delta"],
                    )
                )
                conflicts.append({
                    "kind": "row_product_mismatch",
                    "estimate_id": est_id,
                    "page": it.get("page"),
                    "row": it.get("row"),
                    "expected": res["expected"],
                    "actual": res["actual"],
                    "address": it.get("address"),
                })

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

    def rollup_section(sid: str, seen: set[str] | None = None) -> tuple[Decimal, int]:
        visited = set() if seen is None else seen
        if sid in visited:
            return ZERO, 0
        visited.add(sid)
        total_val = section_sums.get(sid, ZERO)
        total_cnt = section_counts.get(sid, 0)
        for child_id in children_by_parent.get(sid, ()):
            c_val, c_cnt = rollup_section(child_id, visited)
            total_val += c_val
            total_cnt += c_cnt
        return total_val, total_cnt

    section_computed: dict[str, str] = {}
    for sec in sections:
        sec_id = str(sec.get("section_id", ""))
        raw_comp, total_cnt = rollup_section(sec_id)
        comp = round_money(raw_comp)
        section_computed[sec_id] = str(comp)
        decl_raw = sec.get("declared_subtotal")
        decl_dec = parse_decimal_exact(str(decl_raw)) if decl_raw is not None else None
        if decl_dec is not None and total_cnt > 0:
            decl_r = round_money(decl_dec)
            base_tol = Decimal("0.01") * (total_cnt // 2) if sum_policy == "B" else ZERO
            sec_tol = max(base_tol, abs(decl_r) * section_tol_pct) if section_tol_pct > ZERO else base_tol
            if abs(comp - decl_r) > sec_tol:
                delta = str(decl_r - comp)
                diagnostics.append(
                    VerificationDiagnostic(
                        code="section_subtotal_mismatch",
                        level=2,
                        severity="error",
                        message=f"Раздел '{sec.get('title', sec_id)}': сумма позиций {comp} != итог раздела {decl_r}.",
                        non_reaskable=False,
                        expected=str(comp),
                        actual=str(decl_r),
                        delta=delta,
                    )
                )
                conflicts.append({
                    "kind": "section_subtotal_mismatch",
                    "estimate_id": est_id,
                    "section_id": sec_id,
                    "expected_sum": str(comp),
                    "declared_subtotal": str(decl_r),
                })

    return section_computed


def verify_estimate(
    estimate: Mapping[str, Any],
    *,
    policy: Mapping[str, Any] | None = None,
    canonical_unit_aliases: Mapping[str, Sequence[str]] | None = None,
    extra_diagnostics: Sequence[VerificationDiagnostic] = (),
    has_usn_marker: bool = False,
    has_vat_exempt_marker: bool = False,
    paired_lsr: Mapping[str, Any] | None = None,
    previous_ks3: Mapping[str, Any] | None = None,
    paired_ks2_acts: Sequence[Mapping[str, Any]] = (),
    direct_costs_without_ks2: Decimal | str | None = None,
    nmck_limit: Decimal | str | None = None,
    rule_registry: VerificationRuleRegistry | None = None,
    analysis_track: str | None = None,
    ocr_page_ratio: float | None = None,
) -> dict[str, Any]:
    """Runs all 4 deterministic exact verification levels plus `math-graph/1` global audit."""
    cfg = policy or {}
    vpol = VerificationPolicy.from_mapping(cfg)
    line_tol_rub = vpol.line_rounding_tolerance_rub
    line_tol_pct = vpol.line_rounding_tolerance_pct
    section_tol_pct = vpol.section_tolerance_pct
    scale_thousand_tol = vpol.scale_thousand_tolerance_rub
    sum_policy = vpol.sum_policy
    whole_min_rows = vpol.whole_ruble_min_rows
    whole_ratio = vpol.whole_ruble_ratio
    allowed_vat_rates = vpol.allowed_vat_rates
    incl_vat_tokens = vpol.inclusive_vat_tokens

    items: Sequence[Mapping[str, Any]] = estimate.get("items", ())
    sections: Sequence[Mapping[str, Any]] = estimate.get("sections", ())
    totals: Sequence[Mapping[str, Any]] = estimate.get("totals", ())
    passport: Mapping[str, Any] = estimate.get("passport") or {}
    est_type = str(passport.get("type") or passport.get("estimate_type") or "")
    if est_type == "vor":
        vor_diags = list(extra_diagnostics) + verify_vor(
            estimate,
            paired_lsr=paired_lsr,
            canonical_unit_aliases=canonical_unit_aliases,
        )
        v_status = "suspicious" if any(d.severity == "warning" for d in vor_diags) else "valid"
        out = {
            "validation_status": v_status,
            "validation_notes": [d.to_dict() for d in vor_diags],
            "conflicts": [],
            "section_computed": {},
            "total_amount": None,
            "total_amount_kind": None,
            "tax_regime": None,
            "tax_rate": None,
            "scale_thousand_detected": False,
            "whole_ruble_mode": False,
            "repair_targets": [],
        }
        out["triage_class"] = triage_discrepancies(out, analysis_track=analysis_track, ocr_page_ratio=ocr_page_ratio)
        return out
    unit_scale_rub = int(passport.get("unit_scale_rub") or estimate.get("unit_scale_rub") or 1)
    est_id = str(estimate.get("estimate_id", "est_1"))

    diagnostics: list[VerificationDiagnostic] = list(extra_diagnostics)
    conflicts: list[dict[str, Any]] = []

    whole_ruble = detect_whole_ruble_mode(items, min_rows=whole_min_rows, ratio=whole_ratio)
    eff_line_tol_rub = Decimal("1.00") if whole_ruble else line_tol_rub

    item_sum, has_priced_item, section_sums, section_counts = _verify_level1_rows(
        items,
        est_id=est_id,
        eff_line_tol_rub=eff_line_tol_rub,
        line_tol_pct=line_tol_pct,
        canonical_unit_aliases=canonical_unit_aliases,
        diagnostics=diagnostics,
        conflicts=conflicts,
    )
    section_computed = _verify_level2_sections(
        sections,
        est_id=est_id,
        section_sums=section_sums,
        section_counts=section_counts,
        section_tol_pct=section_tol_pct,
        sum_policy=sum_policy,
        diagnostics=diagnostics,
        conflicts=conflicts,
    )
    auth_total, auth_kind, tax_regime, resolved_vat_rate, scale_thousand_detected = verify_tax_totals(
        estimate,
        est_id=est_id,
        totals=totals,
        passport=passport,
        item_count=len(items),
        item_sum=item_sum,
        has_priced_item=has_priced_item,
        unit_scale_rub=unit_scale_rub,
        section_tol_pct=section_tol_pct,
        allowed_vat_rates=allowed_vat_rates,
        has_usn_marker=has_usn_marker,
        has_vat_exempt_marker=has_vat_exempt_marker,
        diagnostics=diagnostics,
        conflicts=conflicts,
        sum_policy=sum_policy,
        scale_thousand_tol=scale_thousand_tol,
        inclusive_vat_tokens=incl_vat_tokens,
    )
    registry = rule_registry or default_verification_registry()
    v_ctx = VerificationContext(
        estimate=estimate,
        policy=vpol,
        item_sum=item_sum,
        has_priced_item=has_priced_item,
        auth_total=auth_total,
        tax_regime=tax_regime,
        resolved_vat_rate=resolved_vat_rate,
        nmck_limit=nmck_limit,
    )
    diagnostics.extend(registry.run(v_ctx))
    if est_type == "act" and paired_lsr is not None:
        diagnostics.extend(
            verify_ks2_against_lsr(
                estimate, paired_lsr, prior_ks2_acts=paired_ks2_acts, canonical_unit_aliases=canonical_unit_aliases
            )
        )
    if est_type == "ks3":
        diagnostics.extend(
            verify_ks3(
                estimate,
                previous_ks3=previous_ks3,
                paired_ks2_acts=paired_ks2_acts,
                direct_costs_without_ks2=direct_costs_without_ks2,
            )
        )

    graph = compile_estimate_to_math_graph(
        estimate,
        policy=cfg,
        whole_ruble=whole_ruble,
        tax_regime=tax_regime,
        resolved_vat_rate=resolved_vat_rate,
    )
    audit = verify_math_graph(graph)

    if any(c.status == "rounding_policy_gap" for c in audit.components):
        diagnostics.append(
            VerificationDiagnostic(
                code="rounding_policy_gap",
                level=2,
                severity="info",
                message="Расхождение суммирования объясняется политикой округления (Политика B).",
                non_reaskable=True,
            )
        )
    for anom in audit.prefilter_anomalies:
        if scale_thousand_detected and anom.kind in ("M1", "M4") and "grand_items_sum" in anom.factor_ids:
            continue
        if anom.kind in ("M1", "M2", "M6", "M7"):
            diagnostics.append(
                VerificationDiagnostic(
                    code=anom.code,
                    level=0,
                    severity="warning",
                    message=anom.detail,
                    non_reaskable=True,
                    delta=anom.delta,
                )
            )

    has_errors = any(d.severity == "error" for d in diagnostics)
    has_warnings = any(d.severity == "warning" for d in diagnostics)
    if has_errors:
        validation_status = "arithmetic_discrepancy_flagged"
    elif has_warnings:
        validation_status = "suspicious"
    else:
        validation_status = "valid"

    repair_targets = build_repair_targets(estimate, diagnostics, section_computed=section_computed)
    result: dict[str, Any] = {
        "validation_status": validation_status,
        "validation_notes": [d.to_dict() for d in diagnostics],
        "conflicts": conflicts,
        "section_computed": section_computed,
        "total_amount": auth_total,
        "total_amount_kind": auth_kind,
        "tax_regime": tax_regime,
        "tax_rate": resolved_vat_rate,
        "scale_thousand_detected": scale_thousand_detected,
        "whole_ruble_mode": whole_ruble,
        "math_graph": graph.to_dict(),
        "math_audit": audit.to_dict(),
        "repair_targets": repair_targets,
    }
    result["triage_class"] = triage_discrepancies(
        result, analysis_track=analysis_track, ocr_page_ratio=ocr_page_ratio
    )
    return result
