"""Level 3 checks: authoritative grand total, x1000 scale, returnables, and 425-FZ tax regimes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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

_REGIME_BY_RATE: Mapping[str, str] = {
    "22": "osno_vat_22",
    "20": "transitional_vat_20",
    "10": "reduced_vat_10",
    "5": "usn_vat_5",
    "7": "usn_vat_7",
}
_USN_REGIME_BY_RATE: Mapping[str, str] = {"5": "usn_vat_5", "7": "usn_vat_7"}


@dataclass(frozen=True)
class _TotalsSummary:
    subtotal_no_vat: Decimal | None
    subtotal_with_comp: Decimal | None
    comp: Decimal | None
    vat: Decimal | None
    vat_label: str
    returnable_sum: Decimal


@dataclass(frozen=True)
class _TolerancePolicy:
    sum_policy: str
    unit_scale_rub: int
    section_tol_pct: Decimal
    scale_thousand_tol: Decimal

    def sum_tol(self, count: int, target: Decimal) -> Decimal:
        base = Decimal("0.01") * (max(1, count) // 2) if self.sum_policy == "B" else ZERO
        if self.unit_scale_rub == 1000:
            base += self.scale_thousand_tol
        return max(base, abs(target) * self.section_tol_pct) if self.section_tol_pct > ZERO else base

    def ratio_tol(self, target: Decimal) -> Decimal:
        base = self.scale_thousand_tol if self.unit_scale_rub == 1000 else ZERO
        return max(base, abs(target) * self.section_tol_pct) if self.section_tol_pct > ZERO else base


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
    for wanted in ("grand_total", "subtotal_with_compensation", "subtotal_no_vat"):
        for node in reversed(totals):
            if node.get("kind") != wanted:
                continue
            raw_val = total_amount_raw(node)
            val = parse_decimal_exact(str(raw_val)) if raw_val is not None else None
            if val is not None:
                return str(round_money(val)), wanted
    if fallback_total is not None:
        val = parse_decimal_exact(str(fallback_total))
        if val is not None:
            return str(round_money(val)), "fallback"
    return None, None


def _resolve_vat_rate(
    totals: Sequence[Mapping[str, Any]],
    declared_vat_rate: str | None,
    allowed_vat_rates: Sequence[str],
) -> str | None:
    for node in totals:
        if node.get("kind") != "vat":
            continue
        if node.get("rate") is not None:
            parsed = parse_decimal_exact(str(node["rate"]))
            if parsed is not None:
                return str(int(parsed)) if parsed == int(parsed) else str(parsed)
        extracted = _extract_vat_rate_from_label(str(node.get("label", "")), allowed_vat_rates)
        if extracted is not None:
            return extracted
    if declared_vat_rate is not None:
        parsed = parse_decimal_exact(str(declared_vat_rate))
        if parsed is not None:
            return str(int(parsed)) if parsed == int(parsed) else str(parsed)
    return None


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
    vat_rate = _resolve_vat_rate(totals, declared_vat_rate, allowed_vat_rates)

    if has_comp or has_usn_marker:
        usn_regime = _USN_REGIME_BY_RATE.get(vat_rate or "")
        if usn_regime is not None:
            return usn_regime, vat_rate
        return "usn_no_vat_compensation", None

    if vat_rate is not None and vat_rate in _REGIME_BY_RATE:
        return _REGIME_BY_RATE[vat_rate], vat_rate
    if vat_rate == "0" or has_vat_exempt_marker:
        return "vat_exempt_no_compensation", "0" if vat_rate == "0" else None
    return None, vat_rate


def _extract_totals_summary(totals: Sequence[Mapping[str, Any]], passport: Mapping[str, Any]) -> _TotalsSummary:
    subtotal_no_vat: Decimal | None = None
    subtotal_with_comp: Decimal | None = None
    comp: Decimal | None = None
    vat: Decimal | None = None
    vat_label = ""
    returnable_sum = ZERO
    for node in totals:
        kind = node.get("kind")
        raw_val = total_amount_raw(node)
        val = parse_decimal_exact(str(raw_val)) if raw_val is not None else None
        if val is None:
            continue
        vr = round_money(val)
        if kind == "subtotal_no_vat":
            subtotal_no_vat = vr
        elif kind == "subtotal_with_compensation":
            subtotal_with_comp = vr
        elif kind == "input_vat_compensation":
            comp = vr
        elif kind == "vat":
            vat = vr
            vat_label = str(node.get("label", ""))
        elif kind == "returnable_informational":
            returnable_sum += vr
    if comp is None and passport.get("input_vat_compensation_amount") is not None:
        parsed_comp = parse_decimal_exact(str(passport["input_vat_compensation_amount"]))
        if parsed_comp is not None:
            comp = round_money(parsed_comp)
    return _TotalsSummary(subtotal_no_vat, subtotal_with_comp, comp, vat, vat_label, returnable_sum)


def _tax_diag(
    code: str,
    message: str,
    expected: Decimal,
    actual: Decimal,
    *,
    severity: str = "error",
    non_reaskable: bool = False,
    include_delta: bool = True,
) -> VerificationDiagnostic:
    return VerificationDiagnostic(
        code=code,
        level=3,
        severity=severity,
        message=message,
        non_reaskable=non_reaskable,
        expected=str(expected),
        actual=str(actual),
        delta=str(actual - expected) if include_delta else None,
    )


def _check_pre_tax_item_sum(
    *,
    est_id: str,
    item_count: int,
    item_sum: Decimal,
    has_priced_item: bool,
    pre_tax_target: Decimal | None,
    tol_policy: _TolerancePolicy,
    diagnostics: list[VerificationDiagnostic],
    conflicts: list[dict[str, Any]],
) -> bool:
    if not has_priced_item or pre_tax_target is None:
        return False
    item_sum_r = round_money(item_sum)
    if abs(item_sum_r - pre_tax_target) <= tol_policy.sum_tol(item_count, pre_tax_target):
        return False
    scaled_div = round_money(item_sum_r / THOUSAND)
    scaled_mul = round_money(item_sum_r * THOUSAND)
    if abs(item_sum_r - pre_tax_target) > tol_policy.scale_thousand_tol and (
        abs(scaled_div - pre_tax_target) <= tol_policy.scale_thousand_tol
        or abs(scaled_mul - pre_tax_target) <= tol_policy.scale_thousand_tol
    ):
        diagnostics.append(
            _tax_diag(
                "scale_thousand_detected",
                f"Обнаружен масштаб тыс. руб. (×1000): {item_sum_r} ≈ {pre_tax_target} тыс. руб.",
                scaled_div,
                pre_tax_target,
                severity="info",
                non_reaskable=True,
                include_delta=False,
            )
        )
        return True
    diagnostics.append(
        _tax_diag(
            "grand_total_mismatch",
            f"Итог: сумма позиций {item_sum_r} != объявленный итог {pre_tax_target}.",
            item_sum_r,
            pre_tax_target,
        )
    )
    conflicts.append(
        {
            "kind": "grand_total_mismatch",
            "estimate_id": est_id,
            "expected_sum": str(item_sum_r),
            "declared_total": str(pre_tax_target),
        }
    )
    return False


def _check_inclusive_vat(
    *,
    summary: _TotalsSummary,
    grand_total_dec: Decimal | None,
    resolved_vat_rate: str | None,
    auth_kind: str | None,
    inclusive_vat_tokens: Sequence[str],
    tol_policy: _TolerancePolicy,
    diagnostics: list[VerificationDiagnostic],
) -> bool:
    from extensions.estimates.verification.graph_compiler import INCLUSIVE_VAT_DENOMINATORS, is_inclusive_vat_label

    if (
        not is_inclusive_vat_label(summary.vat_label, inclusive_vat_tokens)
        or summary.vat is None
        or grand_total_dec is None
        or resolved_vat_rate is None
        or resolved_vat_rate not in INCLUSIVE_VAT_DENOMINATORS
        or auth_kind != "grand_total"
    ):
        return False
    rate_dec = parse_decimal_exact(resolved_vat_rate)
    if rate_dec is None:
        return False
    den = Decimal(INCLUSIVE_VAT_DENOMINATORS[resolved_vat_rate])
    exp_vat = round_money(grand_total_dec * rate_dec / den)
    if abs(summary.vat - exp_vat) > tol_policy.ratio_tol(summary.vat):
        diagnostics.append(
            _tax_diag(
                "vat_mismatch",
                f"В т.ч. НДС {resolved_vat_rate}/{int(den)}: ожидалось {exp_vat}, напечатано {summary.vat}.",
                exp_vat,
                summary.vat,
            )
        )
    return True


def _check_usn_vat(
    *,
    summary: _TotalsSummary,
    base_no_vat: Decimal | None,
    resolved_vat_rate: str,
    tol_policy: _TolerancePolicy,
    diagnostics: list[VerificationDiagnostic],
) -> None:
    rate_dec = parse_decimal_exact(resolved_vat_rate)
    if base_no_vat is None or summary.comp is None or rate_dec is None:
        return
    expected_base = base_no_vat + summary.comp
    if summary.subtotal_with_comp is not None:
        if abs(summary.subtotal_with_comp - expected_base) > tol_policy.sum_tol(2, summary.subtotal_with_comp):
            diagnostics.append(
                _tax_diag(
                    "usn_compensation_base_mismatch",
                    f"УСН: база с компенсацией {summary.subtotal_with_comp} != {base_no_vat} + {summary.comp}.",
                    expected_base,
                    summary.subtotal_with_comp,
                )
            )
        vat_base = summary.subtotal_with_comp
    else:
        vat_base = expected_base
    if summary.vat is not None:
        exp_vat = round_money(vat_base * rate_dec / Decimal("100"))
        if abs(summary.vat - exp_vat) > tol_policy.ratio_tol(summary.vat):
            diagnostics.append(
                _tax_diag(
                    "vat_mismatch",
                    f"УСН НДС {resolved_vat_rate}%: ожидалось {exp_vat} от базы {vat_base}, напечатано {summary.vat}.",
                    exp_vat,
                    summary.vat,
                )
            )


def _check_osno_vat(
    *,
    summary: _TotalsSummary,
    vat_base: Decimal | None,
    grand_total_dec: Decimal | None,
    auth_kind: str | None,
    resolved_vat_rate: str,
    tol_policy: _TolerancePolicy,
    diagnostics: list[VerificationDiagnostic],
) -> None:
    rate_dec = parse_decimal_exact(resolved_vat_rate)
    if vat_base is None or summary.vat is None or rate_dec is None:
        return
    exp_vat = round_money(vat_base * rate_dec / Decimal("100"))
    tol_v = tol_policy.ratio_tol(summary.vat)
    if abs(summary.vat - exp_vat) > tol_v:
        vat_no_ret = (
            round_money((vat_base - summary.returnable_sum) * rate_dec / Decimal("100"))
            if summary.returnable_sum > ZERO
            else None
        )
        if vat_no_ret is not None and abs(summary.vat - vat_no_ret) <= tol_v:
            diagnostics.append(
                _tax_diag(
                    "returnable_subtracted_from_vat_base",
                    "Возвратные суммы ошибочно вычтены из базы НДС.",
                    exp_vat,
                    summary.vat,
                    non_reaskable=True,
                )
            )
        else:
            diagnostics.append(
                _tax_diag(
                    "vat_mismatch",
                    f"НДС {resolved_vat_rate}%: ожидалось {exp_vat}, напечатано {summary.vat}.",
                    exp_vat,
                    summary.vat,
                )
            )
    if grand_total_dec is not None and auth_kind == "grand_total":
        exp_gt = vat_base + summary.vat
        if abs(grand_total_dec - exp_gt) > tol_policy.sum_tol(2, grand_total_dec):
            diagnostics.append(
                _tax_diag(
                    "grand_total_with_vat_mismatch",
                    f"Итого с НДС: ожидалось {exp_gt}, напечатано {grand_total_dec}.",
                    exp_gt,
                    grand_total_dec,
                )
            )


def _check_usn_no_vat(
    *,
    summary: _TotalsSummary,
    base_no_vat: Decimal | None,
    grand_total_dec: Decimal | None,
    auth_kind: str | None,
    tol_policy: _TolerancePolicy,
    diagnostics: list[VerificationDiagnostic],
) -> None:
    if base_no_vat is None or summary.comp is None or grand_total_dec is None or auth_kind != "grand_total":
        return
    exp_gt = base_no_vat + summary.comp
    if abs(grand_total_dec - exp_gt) > tol_policy.sum_tol(2, grand_total_dec):
        diagnostics.append(
            _tax_diag(
                "usn_grand_total_mismatch",
                f"УСН без выходного НДС: ожидалось {exp_gt}, напечатано {grand_total_dec}.",
                exp_gt,
                grand_total_dec,
            )
        )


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
    fallback_total = (
        estimate.get("total_amount") if estimate.get("total_amount") is not None else estimate.get("grand_total")
    )
    auth_total, auth_kind = resolve_authoritative_grand_total(totals, fallback_total)
    summary = _extract_totals_summary(totals, passport)
    tol_policy = _TolerancePolicy(sum_policy, unit_scale_rub, section_tol_pct, scale_thousand_tol)

    pre_tax_target = summary.subtotal_no_vat
    if pre_tax_target is None and summary.vat is None and summary.comp is None and auth_total is not None:
        pre_tax_target = Decimal(auth_total)
    scale_thousand_detected = _check_pre_tax_item_sum(
        est_id=est_id,
        item_count=item_count,
        item_sum=item_sum,
        has_priced_item=has_priced_item,
        pre_tax_target=pre_tax_target,
        tol_policy=tol_policy,
        diagnostics=diagnostics,
        conflicts=conflicts,
    )
    tax_regime, resolved_vat_rate = classify_tax_regime(
        totals,
        declared_vat_rate=estimate.get("tax_rate"),
        has_usn_marker=has_usn_marker,
        has_vat_exempt_marker=has_vat_exempt_marker,
        allowed_vat_rates=allowed_vat_rates,
    )
    grand_total_dec = Decimal(auth_total) if auth_total is not None else None
    if _check_inclusive_vat(
        summary=summary,
        grand_total_dec=grand_total_dec,
        resolved_vat_rate=resolved_vat_rate,
        auth_kind=auth_kind,
        inclusive_vat_tokens=inclusive_vat_tokens,
        tol_policy=tol_policy,
        diagnostics=diagnostics,
    ):
        return auth_total, auth_kind, tax_regime, resolved_vat_rate, scale_thousand_detected

    base_no_vat = (
        summary.subtotal_no_vat
        if summary.subtotal_no_vat is not None
        else (round_money(item_sum) if has_priced_item else None)
    )
    if tax_regime in ("usn_vat_5", "usn_vat_7") and resolved_vat_rate is not None:
        _check_usn_vat(
            summary=summary,
            base_no_vat=base_no_vat,
            resolved_vat_rate=resolved_vat_rate,
            tol_policy=tol_policy,
            diagnostics=diagnostics,
        )
    elif tax_regime in ("osno_vat_22", "transitional_vat_20", "reduced_vat_10") and resolved_vat_rate is not None:
        _check_osno_vat(
            summary=summary,
            vat_base=base_no_vat,
            grand_total_dec=grand_total_dec,
            auth_kind=auth_kind,
            resolved_vat_rate=resolved_vat_rate,
            tol_policy=tol_policy,
            diagnostics=diagnostics,
        )
    elif tax_regime == "usn_no_vat_compensation":
        _check_usn_no_vat(
            summary=summary,
            base_no_vat=base_no_vat,
            grand_total_dec=grand_total_dec,
            auth_kind=auth_kind,
            tol_policy=tol_policy,
            diagnostics=diagnostics,
        )

    return auth_total, auth_kind, tax_regime, resolved_vat_rate, scale_thousand_detected
