"""Level 3 checks: authoritative grand total, x1000 scale, returnables, and 425-FZ tax regimes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from adapters.extensions.structural import parse_decimal_exact

from extensions.estimates.verification.models import (
    THOUSAND,
    ZERO,
    VerificationDiagnostic,
    norm_text,
    round_money,
    total_amount_raw,
)


def _extract_vat_rate_from_label(label: str, allowed_rates: Sequence[str]) -> str | None:
    low = norm_text(label).replace("%", " % ").replace("(", " ").replace(")", " ")
    tokens = low.split()
    for rate in allowed_rates:
        if rate in tokens:
            return rate
    for tok in tokens:
        val = parse_decimal_exact(tok)
        if val is not None and val == int(val):
            s = str(int(val))
            if s in allowed_rates:
                return s
    return None


def resolve_authoritative_grand_total(
    totals: Sequence[Mapping[str, Any]],
    fallback_total: str | None = None,
) -> tuple[str | None, str | None]:
    """Strict total priority: grand_total -> subtotal_with_compensation -> subtotal_no_vat -> fallback.

    Never selects vat, direct_costs, returnable_informational, or arbitrary footer lines.
    """
    priority = ("grand_total", "subtotal_with_compensation", "subtotal_no_vat")
    for wanted in priority:
        for node in reversed(totals):
            kind = node.get("kind")
            if kind != wanted:
                continue
            raw_val = total_amount_raw(node)
            val = parse_decimal_exact(str(raw_val)) if raw_val is not None else None
            if val is not None:
                return str(round_money(val)), kind
    if fallback_total is not None:
        val = parse_decimal_exact(fallback_total)
        if val is not None:
            return str(round_money(val)), "fallback"
    return None, None


def classify_tax_regime(
    totals: Sequence[Mapping[str, Any]],
    *,
    declared_vat_rate: str | None = None,
    has_usn_marker: bool = False,
    has_vat_exempt_marker: bool = False,
    allowed_vat_rates: Sequence[str] = ("22", "20", "10", "7", "5", "0"),
) -> tuple[str | None, str | None]:
    """Classifies estimate into one of the 7 425-FZ (2026) tax regimes."""
    has_comp = any(t.get("kind") == "input_vat_compensation" for t in totals)
    vat_nodes = [t for t in totals if t.get("kind") == "vat"]
    vat_rate: str | None = None
    for node in vat_nodes:
        if node.get("rate") is not None:
            r = parse_decimal_exact(str(node["rate"]))
            if r is not None:
                vat_rate = str(int(r)) if r == int(r) else str(r)
                break
        extracted = _extract_vat_rate_from_label(str(node.get("label", "")), allowed_vat_rates)
        if extracted is not None:
            vat_rate = extracted
            break
    if vat_rate is None and declared_vat_rate is not None:
        r = parse_decimal_exact(str(declared_vat_rate))
        if r is not None:
            vat_rate = str(int(r)) if r == int(r) else str(r)

    if has_comp or has_usn_marker:
        if vat_rate == "5":
            return "usn_vat_5", "5"
        if vat_rate == "7":
            return "usn_vat_7", "7"
        return "usn_no_vat_compensation", None

    if vat_rate == "22":
        return "osno_vat_22", "22"
    if vat_rate == "20":
        return "transitional_vat_20", "20"
    if vat_rate == "10":
        return "reduced_vat_10", "10"
    if vat_rate == "5":
        return "usn_vat_5", "5"
    if vat_rate == "7":
        return "usn_vat_7", "7"
    if vat_rate == "0" or has_vat_exempt_marker:
        return "vat_exempt_no_compensation", "0" if vat_rate == "0" else None
    return None, vat_rate


def verify_tax_totals(
    estimate: Mapping[str, Any],
    *,
    est_id: str,
    totals: Sequence[Mapping[str, Any]],
    passport: Mapping[str, Any],
    item_count: int,
    item_sum: Decimal,
    has_priced_item: bool,
    unit_scale_rub: int,
    section_tol_pct: Decimal,
    allowed_vat_rates: Sequence[str],
    has_usn_marker: bool,
    has_vat_exempt_marker: bool,
    diagnostics: list[VerificationDiagnostic],
    conflicts: list[dict[str, Any]],
    sum_policy: str = "A",
    scale_thousand_tol: Decimal = Decimal("5.00"),
    inclusive_vat_tokens: Sequence[str] = ("в т.ч. ндс", "в том числе ндс", "включая ндс"),
) -> tuple[str | None, str | None, str | None, str | None, bool]:
    """Runs Level 3 exact rational checks and returns (auth_total, auth_kind, tax_regime, vat_rate, scale_thousand)."""
    from extensions.estimates.verification.graph_compiler import INCLUSIVE_VAT_DENOMINATORS, is_inclusive_vat_label

    fallback_total = estimate.get("total_amount") if estimate.get("total_amount") is not None else estimate.get("grand_total")
    auth_total, auth_kind = resolve_authoritative_grand_total(totals, fallback_total)
    subtotal_no_vat_dec: Decimal | None = None
    subtotal_with_comp_dec: Decimal | None = None
    comp_dec: Decimal | None = None
    vat_dec: Decimal | None = None
    vat_label = ""
    returnable_sum = ZERO

    for node in totals:
        k = node.get("kind")
        raw_val = total_amount_raw(node)
        v = parse_decimal_exact(str(raw_val)) if raw_val is not None else None
        if v is None:
            continue
        vr = round_money(v)
        if k == "subtotal_no_vat":
            subtotal_no_vat_dec = vr
        elif k == "subtotal_with_compensation":
            subtotal_with_comp_dec = vr
        elif k == "input_vat_compensation":
            comp_dec = vr
        elif k == "vat":
            vat_dec = vr
            vat_label = str(node.get("label", ""))
        elif k == "returnable_informational":
            returnable_sum += vr

    def _sum_tol(count: int, target: Decimal) -> Decimal:
        # Policy A: exact 0.00 (or 5.00 for thousand scale); Policy B: floor(N/2)*0.01.
        base = Decimal("0.01") * (max(1, count) // 2) if sum_policy == "B" else ZERO
        if unit_scale_rub == 1000:
            base += scale_thousand_tol
        if section_tol_pct > ZERO:
            return max(base, abs(target) * section_tol_pct)
        return base

    def _ratio_tol(target: Decimal) -> Decimal:
        base = scale_thousand_tol if unit_scale_rub == 1000 else ZERO
        if section_tol_pct > ZERO:
            return max(base, abs(target) * section_tol_pct)
        return base

    scale_thousand_detected = False
    pre_tax_target: Decimal | None = subtotal_no_vat_dec
    if pre_tax_target is None and vat_dec is None and comp_dec is None and auth_total is not None:
        pre_tax_target = Decimal(auth_total)

    if has_priced_item and pre_tax_target is not None:
        item_sum_r = round_money(item_sum)
        gt_tol = _sum_tol(item_count, pre_tax_target)
        if abs(item_sum_r - pre_tax_target) > gt_tol:
            scaled_div = round_money(item_sum_r / THOUSAND)
            scaled_mul = round_money(item_sum_r * THOUSAND)
            # Auto-detect x1000 scale shift via exact +-5.00 rub preimage even without passport flag.
            if abs(item_sum_r - pre_tax_target) > scale_thousand_tol and (
                abs(scaled_div - pre_tax_target) <= scale_thousand_tol
                or abs(scaled_mul - pre_tax_target) <= scale_thousand_tol
            ):
                scale_thousand_detected = True
                diagnostics.append(
                    VerificationDiagnostic(
                        code="scale_thousand_detected",
                        level=3,
                        severity="info",
                        message=f"Обнаружен масштаб тыс. руб. (×1000): {item_sum_r} ≈ {pre_tax_target} тыс. руб.",
                        non_reaskable=True,
                        expected=str(scaled_div),
                        actual=str(pre_tax_target),
                    )
                )
            else:
                delta = str(pre_tax_target - item_sum_r)
                diagnostics.append(
                    VerificationDiagnostic(
                        code="grand_total_mismatch",
                        level=3,
                        severity="error",
                        message=f"Итог: сумма позиций {item_sum_r} != объявленный итог {pre_tax_target}.",
                        non_reaskable=False,
                        expected=str(item_sum_r),
                        actual=str(pre_tax_target),
                        delta=delta,
                    )
                )
                conflicts.append({
                    "kind": "grand_total_mismatch",
                    "estimate_id": est_id,
                    "expected_sum": str(item_sum_r),
                    "declared_total": str(pre_tax_target),
                })

    tax_regime, resolved_vat_rate = classify_tax_regime(
        totals,
        declared_vat_rate=estimate.get("tax_rate"),
        has_usn_marker=has_usn_marker,
        has_vat_exempt_marker=has_vat_exempt_marker,
        allowed_vat_rates=allowed_vat_rates,
    )

    if comp_dec is None and passport.get("input_vat_compensation_amount") is not None:
        parsed_comp = parse_decimal_exact(str(passport["input_vat_compensation_amount"]))
        if parsed_comp is not None:
            comp_dec = round_money(parsed_comp)

    grand_total_dec = Decimal(auth_total) if auth_total is not None else None
    inclusive_vat = is_inclusive_vat_label(vat_label, inclusive_vat_tokens)

    if (
        inclusive_vat
        and vat_dec is not None
        and grand_total_dec is not None
        and resolved_vat_rate in INCLUSIVE_VAT_DENOMINATORS
        and auth_kind == "grand_total"
    ):
        den = Decimal(INCLUSIVE_VAT_DENOMINATORS[resolved_vat_rate])
        exp_vat = round_money(grand_total_dec * Decimal(resolved_vat_rate) / den)
        tol_v = _ratio_tol(vat_dec)
        if abs(vat_dec - exp_vat) > tol_v:
            diagnostics.append(
                VerificationDiagnostic(
                    code="vat_mismatch",
                    level=3,
                    severity="error",
                    message=f"В т.ч. НДС {resolved_vat_rate}/{int(den)}: ожидалось {exp_vat}, напечатано {vat_dec}.",
                    non_reaskable=False,
                    expected=str(exp_vat),
                    actual=str(vat_dec),
                    delta=str(vat_dec - exp_vat),
                )
            )
        return auth_total, auth_kind, tax_regime, resolved_vat_rate, scale_thousand_detected

    if tax_regime in ("usn_vat_5", "usn_vat_7") and resolved_vat_rate is not None:
        base_no_vat = subtotal_no_vat_dec if subtotal_no_vat_dec is not None else (round_money(item_sum) if has_priced_item else None)
        if base_no_vat is not None and comp_dec is not None:
            expected_base_with_comp = base_no_vat + comp_dec
            if subtotal_with_comp_dec is not None:
                tol_c = _sum_tol(2, subtotal_with_comp_dec)
                if abs(subtotal_with_comp_dec - expected_base_with_comp) > tol_c:
                    diagnostics.append(
                        VerificationDiagnostic(
                            code="usn_compensation_base_mismatch",
                            level=3,
                            severity="error",
                            message=f"УСН: база с компенсацией {subtotal_with_comp_dec} != {base_no_vat} + {comp_dec}.",
                            non_reaskable=False,
                            expected=str(expected_base_with_comp),
                            actual=str(subtotal_with_comp_dec),
                            delta=str(subtotal_with_comp_dec - expected_base_with_comp),
                        )
                    )
                vat_base = subtotal_with_comp_dec
            else:
                vat_base = expected_base_with_comp
            if vat_dec is not None:
                exp_vat = round_money(vat_base * Decimal(resolved_vat_rate) / Decimal("100"))
                tol_v = _ratio_tol(vat_dec)
                if abs(vat_dec - exp_vat) > tol_v:
                    diagnostics.append(
                        VerificationDiagnostic(
                            code="vat_mismatch",
                            level=3,
                            severity="error",
                            message=f"УСН НДС {resolved_vat_rate}%: ожидалось {exp_vat} от базы {vat_base}, напечатано {vat_dec}.",
                            non_reaskable=False,
                            expected=str(exp_vat),
                            actual=str(vat_dec),
                            delta=str(vat_dec - exp_vat),
                        )
                    )
    elif tax_regime in ("osno_vat_22", "transitional_vat_20", "reduced_vat_10") and resolved_vat_rate is not None:
        vat_base = subtotal_no_vat_dec if subtotal_no_vat_dec is not None else (round_money(item_sum) if has_priced_item else None)
        if vat_base is not None and vat_dec is not None:
            exp_vat = round_money(vat_base * Decimal(resolved_vat_rate) / Decimal("100"))
            tol_v = _ratio_tol(vat_dec)
            if abs(vat_dec - exp_vat) > tol_v:
                if returnable_sum > ZERO:
                    vat_no_ret = round_money((vat_base - returnable_sum) * Decimal(resolved_vat_rate) / Decimal("100"))
                    if abs(vat_dec - vat_no_ret) <= tol_v:
                        diagnostics.append(
                            VerificationDiagnostic(
                                code="returnable_subtracted_from_vat_base",
                                level=3,
                                severity="error",
                                message="Возвратные суммы ошибочно вычтены из базы НДС.",
                                non_reaskable=True,
                                expected=str(exp_vat),
                                actual=str(vat_dec),
                                delta=str(vat_dec - exp_vat),
                            )
                        )
                    else:
                        diagnostics.append(
                            VerificationDiagnostic(
                                code="vat_mismatch",
                                level=3,
                                severity="error",
                                message=f"НДС {resolved_vat_rate}%: ожидалось {exp_vat}, напечатано {vat_dec}.",
                                non_reaskable=False,
                                expected=str(exp_vat),
                                actual=str(vat_dec),
                                delta=str(vat_dec - exp_vat),
                            )
                        )
                else:
                    diagnostics.append(
                        VerificationDiagnostic(
                            code="vat_mismatch",
                            level=3,
                            severity="error",
                            message=f"НДС {resolved_vat_rate}%: ожидалось {exp_vat}, напечатано {vat_dec}.",
                            non_reaskable=False,
                            expected=str(exp_vat),
                            actual=str(vat_dec),
                            delta=str(vat_dec - exp_vat),
                        )
                    )
            if grand_total_dec is not None and auth_kind == "grand_total":
                exp_gt = vat_base + vat_dec
                tol_gt = _sum_tol(2, grand_total_dec)
                if abs(grand_total_dec - exp_gt) > tol_gt:
                    diagnostics.append(
                        VerificationDiagnostic(
                            code="grand_total_with_vat_mismatch",
                            level=3,
                            severity="error",
                            message=f"Итого с НДС: ожидалось {exp_gt}, напечатано {grand_total_dec}.",
                            non_reaskable=False,
                            expected=str(exp_gt),
                            actual=str(grand_total_dec),
                            delta=str(grand_total_dec - exp_gt),
                        )
                    )
    elif tax_regime == "usn_no_vat_compensation":
        base_no_vat = subtotal_no_vat_dec if subtotal_no_vat_dec is not None else (round_money(item_sum) if has_priced_item else None)
        if base_no_vat is not None and comp_dec is not None and grand_total_dec is not None and auth_kind == "grand_total":
            exp_gt = base_no_vat + comp_dec
            tol_gt = _sum_tol(2, grand_total_dec)
            if abs(grand_total_dec - exp_gt) > tol_gt:
                diagnostics.append(
                    VerificationDiagnostic(
                        code="usn_grand_total_mismatch",
                        level=3,
                        severity="error",
                        message=f"УСН без выходного НДС: ожидалось {exp_gt}, напечатано {grand_total_dec}.",
                        non_reaskable=False,
                        expected=str(exp_gt),
                        actual=str(grand_total_dec),
                        delta=str(grand_total_dec - exp_gt),
                    )
                )

    return auth_total, auth_kind, tax_regime, resolved_vat_rate, scale_thousand_detected
