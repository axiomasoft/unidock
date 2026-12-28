"""Level 4 KS-2 and KS-3 cross-document verifiers (exact Decimal, zero regexes)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from adapters.extensions.structural import parse_decimal_exact

from extensions.estimates.normalization.units import normalize_unit
from extensions.estimates.verification.models import (
    ZERO,
    VerificationDiagnostic,
    norm_text,
    round_money,
    total_amount_raw,
)


def _ks2_pos_key(pos_no: Any, code: Any) -> str | None:
    p = str(pos_no or "").strip()
    c = norm_text(str(code or ""))
    if not p and not c:
        return None
    return f"{p}|{c}"


def _row_ks2_pos(row: Mapping[str, Any]) -> Any:
    attrs = row.get("attributes")
    if isinstance(attrs, Mapping) and attrs.get("estimate_position_no") is not None:
        return attrs["estimate_position_no"]
    return row.get("estimate_position_no") or row.get("source_position_number")


def verify_ks2_against_lsr(
    ks2_estimate: Mapping[str, Any],
    paired_lsr: Mapping[str, Any],
    *,
    prior_ks2_acts: Sequence[Mapping[str, Any]] = (),
    canonical_unit_aliases: Mapping[str, Sequence[str]] | None = None,
    quantity_tolerance: Decimal = Decimal("0.001"),
) -> list[VerificationDiagnostic]:
    """Verify cumulative KS-2 volumes satisfy sum(Q_KS2) <= Q_LSR per (position_no, code)."""
    lsr_volumes: dict[str, tuple[Decimal, str]] = {}
    for row in paired_lsr.get("items") or paired_lsr.get("rows") or ():
        if row.get("row_type", "item") != "item":
            continue
        qty = parse_decimal_exact(str(row.get("quantity") or "")) if row.get("quantity") is not None else None
        key = _ks2_pos_key(row.get("source_position_number"), row.get("code"))
        if qty is None or key is None:
            continue
        _, mult, base_u = normalize_unit(row.get("unit"), canonical_unit_aliases)
        scaled = qty * mult
        if key not in lsr_volumes:
            lsr_volumes[key] = (scaled, base_u)
        else:
            prev_q, prev_u = lsr_volumes[key]
            lsr_volumes[key] = (prev_q + scaled, prev_u or base_u)

    cumulative: dict[str, Decimal] = {}
    ks2_units: dict[str, str] = {}
    unit_mismatches: set[str] = set()
    row_idx_by_key: dict[str, int | None] = {}

    def accumulate(act: Mapping[str, Any], record_idx: bool) -> None:
        for row in act.get("items") or act.get("rows") or ():
            if row.get("row_type", "item") != "item":
                continue
            qty = parse_decimal_exact(str(row.get("quantity") or "")) if row.get("quantity") is not None else None
            key = _ks2_pos_key(_row_ks2_pos(row), row.get("code"))
            if qty is None or key is None:
                continue
            _, mult, base_u = normalize_unit(row.get("unit"), canonical_unit_aliases)
            if key in lsr_volumes and base_u and lsr_volumes[key][1] and base_u != lsr_volumes[key][1]:
                unit_mismatches.add(key)
                ks2_units[key] = base_u
            cumulative[key] = cumulative.get(key, ZERO) + (qty * mult)
            if record_idx:
                ridx = row.get("row_index")
                row_idx_by_key[key] = ridx if isinstance(ridx, int) else None

    for prior in prior_ks2_acts:
        accumulate(prior, record_idx=False)
    accumulate(ks2_estimate, record_idx=True)

    diags: list[VerificationDiagnostic] = []
    for key, cum_q in cumulative.items():
        if key not in lsr_volumes:
            continue
        ridx = row_idx_by_key.get(key)
        lsr_q, lsr_u = lsr_volumes[key]
        if key in unit_mismatches:
            act_u = ks2_units.get(key, "")
            diags.append(
                VerificationDiagnostic(
                    code="ks2_lsr_unit_mismatch",
                    level=4,
                    severity="error",
                    message=f"КС-2 ({key}): несовместимые ед. изм. «{act_u}» (КС-2) и «{lsr_u}» (ЛСР).",
                    non_reaskable=False,
                    row_index=ridx,
                    expected=lsr_u,
                    actual=act_u,
                )
            )
            continue
        excess = cum_q - lsr_q
        if excess > quantity_tolerance:
            diags.append(
                VerificationDiagnostic(
                    code="ks2_cumulative_exceeds_lsr",
                    level=4,
                    severity="error",
                    message=f"КС-2 ({key}): накопленный объём {cum_q} превышает ЛСР ({lsr_q}) на {excess}.",
                    non_reaskable=False,
                    row_index=ridx,
                    expected=str(lsr_q),
                    actual=str(cum_q),
                    delta=str(excess),
                )
            )
    return diags


def _extract_ks3_amounts(row: Mapping[str, Any]) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    raw_attrs = row.get("attributes")
    attrs = raw_attrs if isinstance(raw_attrs, Mapping) else {}
    raw_ks3 = row.get("ks3_amounts")
    ks3 = raw_ks3 if isinstance(raw_ks3, Mapping) else attrs.get("ks3_amounts")
    if not isinstance(ks3, Mapping):
        return None, None, None

    def _p(key: str) -> Decimal | None:
        raw = ks3.get(key)
        return parse_decimal_exact(str(raw)) if raw is not None else None

    return _p("since_start"), _p("since_year_start"), _p("reporting_period")


def _ks3_match_key(row: Mapping[str, Any]) -> str:
    code = norm_text(str(row.get("code") or ""))
    if code:
        return f"code:{code}"
    pos = str(row.get("source_position_number") or "").strip()
    if pos:
        return f"pos:{pos}"
    return f"name:{norm_text(str(row.get('name') or ''))[:40]}"


def _same_calendar_year(prev_est: Mapping[str, Any], curr_est: Mapping[str, Any]) -> bool:
    def _year(est: Mapping[str, Any]) -> str | None:
        raw_pp = est.get("passport")
        pp = raw_pp if isinstance(raw_pp, Mapping) else {}
        for k in ("period_end", "document_date"):
            val = est.get(k) or pp.get(k)
            if isinstance(val, str) and len(val) >= 4 and val[:4].isdigit():
                return val[:4]
        return None

    py, cy = _year(prev_est), _year(curr_est)
    return True if (py is None or cy is None) else py == cy


def _subtotal_no_vat(est: Mapping[str, Any]) -> Decimal | None:
    for node in est.get("totals", ()):
        if node.get("kind") == "subtotal_no_vat":
            raw = total_amount_raw(node)
            val = parse_decimal_exact(str(raw)) if raw is not None else None
            if val is not None:
                return round_money(val)
    return None


def _act_subtotal_no_vat(act: Mapping[str, Any]) -> Decimal | None:
    sub = _subtotal_no_vat(act)
    if sub is not None:
        return sub
    running = ZERO
    has_any = False
    for row in act.get("items") or act.get("rows") or ():
        if row.get("row_type", "item") != "item":
            continue
        raw = row.get("total_price_curr") if row.get("total_price_curr") is not None else row.get("total")
        val = parse_decimal_exact(str(raw)) if raw is not None else None
        if val is not None:
            running += round_money(val)
            has_any = True
    if has_any:
        return running
    ta = act.get("total_amount")
    val = parse_decimal_exact(str(ta)) if ta is not None else None
    return round_money(val) if val is not None else None


_Ks3Row = tuple[Mapping[str, Any], Decimal | None, Decimal | None, Decimal | None]


def _check_ks3_monotonicity(ks3_rows: Sequence[_Ks3Row], diags: list[VerificationDiagnostic]) -> None:
    for row, c4, c5, c6 in ks3_rows:
        if row.get("is_deductible"):
            continue
        ridx = row.get("row_index") if isinstance(row.get("row_index"), int) else None
        violated = (
            (c6 is not None and c6 < ZERO)
            or (c5 is not None and c6 is not None and c5 < c6)
            or (c4 is not None and c5 is not None and c4 < c5)
            or (c4 is not None and c6 is not None and c4 < c6)
        )
        if violated:
            diags.append(
                VerificationDiagnostic(
                    code="ks3_monotonicity_violation",
                    level=4,
                    severity="error",
                    message=f"КС-3 (row_index={ridx}): нарушена монотонность гр.4 ({c4}) >= гр.5 ({c5}) >= гр.6 ({c6}) >= 0.",
                    non_reaskable=False,
                    row_index=ridx,
                )
            )


def _check_ks3_previous_balance(
    ks3_estimate: Mapping[str, Any],
    ks3_rows: Sequence[_Ks3Row],
    previous_ks3: Mapping[str, Any],
    diags: list[VerificationDiagnostic],
) -> None:
    prev_map: dict[str, tuple[Decimal | None, Decimal | None]] = {}
    for prow in previous_ks3.get("rows") or previous_ks3.get("items") or ():
        p4, p5, _ = _extract_ks3_amounts(prow)
        if p4 is not None or p5 is not None:
            prev_map[_ks3_match_key(prow)] = (p4, p5)
    same_year = _same_calendar_year(previous_ks3, ks3_estimate)
    for row, c4, c5, c6 in ks3_rows:
        prev_pair = prev_map.get(_ks3_match_key(row))
        if prev_pair is None and len(ks3_rows) == 1 and len(prev_map) == 1:
            prev_pair = next(iter(prev_map.values()))
        if prev_pair is None or c6 is None:
            continue
        p4, p5 = prev_pair
        ridx = row.get("row_index") if isinstance(row.get("row_index"), int) else None
        if c4 is not None and p4 is not None:
            exp4 = round_money(p4 + c6)
            if abs(c4 - exp4) > Decimal("0.02"):
                diags.append(
                    VerificationDiagnostic(
                        code="ks3_period_balance_violation",
                        level=4,
                        severity="error",
                        message=f"КС-3 баланс с начала работ (row_index={ridx}): {c4} != {p4} + {c6} ({exp4}).",
                        non_reaskable=False,
                        row_index=ridx,
                        expected=str(exp4),
                        actual=str(c4),
                        delta=str(c4 - exp4),
                    )
                )
        if same_year and c5 is not None and p5 is not None:
            exp5 = round_money(p5 + c6)
            if abs(c5 - exp5) > Decimal("0.02"):
                diags.append(
                    VerificationDiagnostic(
                        code="ks3_period_balance_violation",
                        level=4,
                        severity="error",
                        message=f"КС-3 баланс с начала года (row_index={ridx}): {c5} != {p5} + {c6} ({exp5}).",
                        non_reaskable=False,
                        row_index=ridx,
                        expected=str(exp5),
                        actual=str(c5),
                        delta=str(c5 - exp5),
                    )
                )


def _check_ks3_footer_and_ks2(
    ks3_estimate: Mapping[str, Any],
    ks3_rows: Sequence[_Ks3Row],
    paired_ks2_acts: Sequence[Mapping[str, Any]],
    direct_costs_without_ks2: Decimal | str | None,
    diags: list[VerificationDiagnostic],
) -> None:
    summary_c6 = [c6 for row, _, _, c6 in ks3_rows if row.get("row_type") == "summary_row" and c6 is not None]
    source_c6 = summary_c6 if summary_c6 else [c6 for _, _, _, c6 in ks3_rows if c6 is not None]
    col6_total = round_money(sum(source_c6, ZERO)) if source_c6 else None
    footer_no_vat = _subtotal_no_vat(ks3_estimate)
    if col6_total is not None and footer_no_vat is not None and abs(col6_total - footer_no_vat) > Decimal("0.05"):
        diags.append(
            VerificationDiagnostic(
                code="ks3_period_balance_violation",
                level=4,
                severity="error",
                message=f"Сверка КС-3: итог гр.6 ({col6_total}) != итогу без НДС в концовке ({footer_no_vat}).",
                non_reaskable=False,
                expected=str(col6_total),
                actual=str(footer_no_vat),
                delta=str(footer_no_vat - col6_total),
            )
        )
    if not paired_ks2_acts:
        return
    ks2_sum = sum((s for s in (_act_subtotal_no_vat(a) for a in paired_ks2_acts) if s is not None), ZERO)
    direct_val = (
        parse_decimal_exact(str(direct_costs_without_ks2)) if direct_costs_without_ks2 is not None else None
    ) or ZERO
    expected_c6 = round_money(ks2_sum + direct_val)
    actual_c6 = col6_total if col6_total is not None else footer_no_vat
    if actual_c6 is not None and abs(actual_c6 - expected_c6) > max(
        Decimal("0.05"), Decimal("0.01") * max(1, len(paired_ks2_acts))
    ):
        diags.append(
            VerificationDiagnostic(
                code="ks3_ks2_reconciliation_mismatch",
                level=4,
                severity="error",
                message=f"Сверка КС-3↔КС-2: гр.6 ({actual_c6}) != ∑КС-2 ({ks2_sum}) + прямые ({direct_val}) = {expected_c6}.",
                non_reaskable=False,
                expected=str(expected_c6),
                actual=str(actual_c6),
                delta=str(actual_c6 - expected_c6),
            )
        )


def verify_ks3(
    ks3_estimate: Mapping[str, Any],
    *,
    previous_ks3: Mapping[str, Any] | None = None,
    paired_ks2_acts: Sequence[Mapping[str, Any]] = (),
    direct_costs_without_ks2: Decimal | str | None = None,
) -> list[VerificationDiagnostic]:
    """Run Level-4 KS-3 monotonicity, period balance, footer, and KS-2 reconciliation checks."""
    all_rows: Sequence[Mapping[str, Any]] = ks3_estimate.get("rows") or ks3_estimate.get("items") or ()
    ks3_rows: list[_Ks3Row] = []
    for row in all_rows:
        c4, c5, c6 = _extract_ks3_amounts(row)
        if any(v is not None for v in (c4, c5, c6)):
            ks3_rows.append((row, c4, c5, c6))

    diags: list[VerificationDiagnostic] = []
    _check_ks3_monotonicity(ks3_rows, diags)
    if previous_ks3 is not None:
        _check_ks3_previous_balance(ks3_estimate, ks3_rows, previous_ks3, diags)
    _check_ks3_footer_and_ks2(ks3_estimate, ks3_rows, paired_ks2_acts, direct_costs_without_ks2, diags)
    return diags
