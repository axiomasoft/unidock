"""5-class deterministic discrepancy triage and exact Decimal re-ask budget gate."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from adapters.extensions.structural import parse_decimal_exact

from extensions.estimates.verification.models import ZERO

DETERMINISTIC_TRACKS = frozenset({"track1_native", "track2a_hybrid_excel", "track2a_smeta_ru_structured"})
DEFAULT_NON_REASKABLE_CODES = frozenset(
    {
        "scale_thousand_detected",
        "vat_rate_inertia_20_vs_22",
        "unit_multiplier_mismatch",
        "incomplete_arps_resources",
        "vor_formula_mismatch",
        "vor_formula_invalid",
        "vor_missing_quantity",
        "vor_lsr_volume_mismatch",
        "vor_lsr_unit_mismatch",
        "vor_unexpected_price",
        "missing_prices",
        "audit_209_pr_banned_coeff",
        "audit_210_pr_sp_range",
        "audit_42_pr_outdated_base",
        "audit_42_pr_missing_index_letter",
        "nmck_exceeded",
        "nmck_variance_recorded",
        "nmck_deflator_mismatch",
        "cost_coverage_incomplete",
        "mds_column_6_7_swap_corrected",
        "model_unreadable_fields",
        "rounding_policy_gap",
    }
)


def _diag_field(diag: Any, name: str, default: Any = None) -> Any:
    return diag.get(name, default) if isinstance(diag, Mapping) else getattr(diag, name, default)


def build_repair_targets(
    estimate: Mapping[str, Any],
    diagnostics: Sequence[Any],
    *,
    section_computed: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Build targeted repair payloads strictly from re-askable error diagnostics."""
    targets: list[dict[str, Any]] = []
    est_ord = int(estimate.get("ordinal") or 1)
    for diag in diagnostics:
        code = str(_diag_field(diag, "code", ""))
        severity = str(_diag_field(diag, "severity", ""))
        non_reaskable = bool(_diag_field(diag, "non_reaskable", False)) or code in DEFAULT_NON_REASKABLE_CODES
        if severity != "error" or non_reaskable:
            if code != "position_number_gap":
                continue
        ridx = _diag_field(diag, "row_index")
        delta = _diag_field(diag, "delta")
        expected = _diag_field(diag, "expected")
        actual = _diag_field(diag, "actual")
        target: dict[str, Any] = {
            "estimate_ordinal": est_ord,
            "reason": code,
            "level": int(_diag_field(diag, "level", 1)),
            "row_index": ridx if isinstance(ridx, int) else None,
            "declared_subtotal": actual,
            "computed_subtotal": expected,
            "delta": delta,
            "message": str(_diag_field(diag, "message", "")),
            "section_count": len(section_computed or {}),
        }
        if code == "position_number_gap":
            target["missing_position_numbers"] = True
        targets.append(target)
    return targets


def triage_discrepancies(
    verification_result: Mapping[str, Any],
    *,
    analysis_track: str | None = None,
    ocr_page_ratio: float | None = None,
) -> str:
    """Classify discrepancies into one of 5 deterministic triage classes before spending LLM tokens."""
    if analysis_track is not None and analysis_track in DETERMINISTIC_TRACKS:
        return "probable_author_error"
    notes = verification_result.get("validation_notes") or ()
    for note in notes:
        code = str(_diag_field(note, "code", ""))
        if "column_swap" in code or "column10_" in code or "scale_thousand" in code:
            return "systematic_col_swap"
        if "deductible" in code or "returnable" in code:
            return "sign_or_returnable"

    targets = verification_result.get("repair_targets") or ()
    max_abs_delta = ZERO
    has_missing = False
    for target in targets:
        if target.get("missing_position_numbers"):
            has_missing = True
        delta_raw = target.get("delta")
        parsed = parse_decimal_exact(str(delta_raw)) if delta_raw is not None else None
        if parsed is not None:
            max_abs_delta = max(max_abs_delta, abs(parsed))

    if targets and max_abs_delta <= Decimal("0.05"):
        return "rounding_drift"
    if ocr_page_ratio is not None and ocr_page_ratio <= 0.0001 and not has_missing and targets:
        return "probable_author_error"
    return "likely_extraction_error"


def decide_reask(
    verification_result: Mapping[str, Any],
    *,
    analysis_track: str | None = None,
    reask_count: int = 0,
    max_reasks: int = 1,
    primary_cost_usd: str | Decimal | None = None,
    reask_estimated_cost_usd: str | Decimal | None = None,
    cumulative_reask_cost_usd: str | Decimal = "0",
    budget_cap_ratio: str | Decimal = "0.35",
    discrepancy_ratio: str | Decimal | None = None,
    ocr_page_ratio: float | None = None,
) -> dict[str, Any]:
    """Exact Decimal budget and retry controller (max 1 attempt, <= 35% of primary cost)."""
    if reask_count < 0:
        raise ValueError("reask_count_must_be_non_negative")
    cap_ratio = min(Decimal(str(budget_cap_ratio)), Decimal("0.35"))
    effective_max = min(max_reasks, 1)
    triage_cls = triage_discrepancies(
        verification_result, analysis_track=analysis_track, ocr_page_ratio=ocr_page_ratio
    )
    targets = list(verification_result.get("repair_targets") or ())
    notes = verification_result.get("validation_notes") or ()

    def _decline(reason: str) -> dict[str, Any]:
        return {
            "should_reask": False,
            "reason": reason,
            "triage_class": triage_cls,
            "targets": targets,
            "terminal_status": verification_result.get("validation_status"),
        }

    if analysis_track is not None and analysis_track in DETERMINISTIC_TRACKS:
        return _decline("deterministic_track_source_error")
    if not targets:
        only_non_reaskable = bool(notes) and all(
            bool(_diag_field(n, "non_reaskable", False))
            or str(_diag_field(n, "code", "")) in DEFAULT_NON_REASKABLE_CODES
            for n in notes
        )
        return _decline("only_non_reaskable_diagnostics" if only_non_reaskable else "no_repair_target")
    if reask_count >= effective_max:
        return _decline("reask_exhausted")

    if discrepancy_ratio is not None:
        eff_ratio: Decimal | None = Decimal(str(discrepancy_ratio))
    else:
        eff_ratio = ZERO
        for t in targets:
            decl = parse_decimal_exact(str(t["declared_subtotal"])) if t.get("declared_subtotal") is not None else None
            comp = parse_decimal_exact(str(t["computed_subtotal"])) if t.get("computed_subtotal") is not None else None
            if decl is None or comp is None:
                continue
            diff = abs(decl - comp)
            if abs(decl) == ZERO:
                if diff > ZERO:
                    eff_ratio = None
                    break
                continue
            eff_ratio = max(eff_ratio, diff / abs(decl))
    if eff_ratio is None or eff_ratio > cap_ratio:
        return _decline("discrepancy_ratio_exceeded")

    if primary_cost_usd is None or reask_estimated_cost_usd is None:
        return _decline("budget_pricing_unavailable")
    p_cost = Decimal(str(primary_cost_usd))
    n_cost = Decimal(str(reask_estimated_cost_usd))
    c_cost = Decimal(str(cumulative_reask_cost_usd))
    if n_cost <= ZERO:
        return _decline("budget_pricing_unavailable")
    if p_cost <= ZERO or (c_cost + n_cost) > (p_cost * cap_ratio):
        return _decline("budget_cap_exceeded")

    return {
        "should_reask": True,
        "reason": "repair_target_approved",
        "triage_class": triage_cls,
        "targets": targets,
        "prompt_step": "extraction:repair",
        "terminal_status": None,
    }
