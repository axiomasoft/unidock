"""Level 1 arithmetic checks: dual rounding equations and BIM/RIM column swap inspection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from adapters.extensions.structural import parse_decimal_exact

from extensions.estimates.normalization.units import normalize_unit
from extensions.estimates.verification.models import (
    ONE,
    ZERO,
    VerificationDiagnostic,
    norm_text,
    round_money,
)


def _eval_dual_pair(qty: Decimal, price: Decimal, k: Decimal, addon: Decimal) -> tuple[Decimal, Decimal]:
    variant_a = round_money(qty * price * k) + addon
    unit_scaled = round_money(price * k)
    variant_b = round_money(qty * unit_scaled) + addon
    return variant_a, variant_b


def check_dual_rounding_equation(
    quantity: Decimal,
    price: Decimal,
    actual_total: Decimal,
    *,
    factors: Sequence[Decimal] = (),
    unit: str | None = None,
    line_tolerance_rub: Decimal = Decimal("0.00"),
    line_tolerance_pct: Decimal = Decimal("0"),
    extra_addon: Decimal | None = None,
    indexed_expected: Decimal | None = None,
    allow_direct_without_addon: bool = False,
    canonical_unit_aliases: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Dual rounding equation check (Variant A vs Variant B) with exact Policy A rounding bounds."""
    actual = round_money(actual_total)
    addon = round_money(extra_addon) if extra_addon is not None else ZERO
    k_res = ONE
    for f in factors:
        k_res *= f
    has_factors = bool(factors)

    def tol_for(expected: Decimal) -> Decimal:
        if line_tolerance_pct == ZERO:
            return line_tolerance_rub
        return max(line_tolerance_rub, abs(expected) * line_tolerance_pct)

    exp_a, exp_b = _eval_dual_pair(quantity, price, k_res, addon)
    tol = tol_for(exp_a)
    if abs(actual - exp_a) <= tol or abs(actual - exp_b) <= tol:
        return {
            "matched": True,
            "unit_multiplier_mismatch": False,
            "expected": str(exp_a),
            "actual": str(actual),
            "delta": str(actual - exp_a),
        }

    if has_factors or (allow_direct_without_addon and addon != ZERO):
        direct_raw = round_money(quantity * price)
        direct_with_addon = direct_raw + addon
        direct_tol = tol_for(direct_raw)
        if abs(actual - direct_with_addon) <= direct_tol:
            return {
                "matched": True,
                "unit_multiplier_mismatch": False,
                "expected": str(direct_with_addon),
                "actual": str(actual),
                "delta": str(actual - direct_with_addon),
            }
        if allow_direct_without_addon and abs(actual - direct_raw) <= direct_tol:
            return {
                "matched": True,
                "unit_multiplier_mismatch": False,
                "expected": str(direct_raw),
                "actual": str(actual),
                "delta": str(actual - direct_raw),
            }

    if indexed_expected is not None:
        idx_rounded = round_money(indexed_expected)
        if abs(actual - idx_rounded) <= tol_for(idx_rounded):
            return {
                "matched": True,
                "unit_multiplier_mismatch": False,
                "expected": str(idx_rounded),
                "actual": str(actual),
                "delta": str(actual - idx_rounded),
            }

    _, multiplier, _ = normalize_unit(unit, canonical_unit_aliases)
    if multiplier != ONE and multiplier > ZERO:
        scaled_qty = quantity / multiplier
        s_a, s_b = _eval_dual_pair(scaled_qty, price, k_res, addon)
        s_tol = tol_for(s_a)
        if abs(actual - s_a) <= s_tol or abs(actual - s_b) <= s_tol:
            return {
                "matched": False,
                "unit_multiplier_mismatch": True,
                "expected": str(s_a),
                "actual": str(actual),
                "delta": str(actual - exp_a),
            }
        if has_factors:
            s_direct = round_money(scaled_qty * price) + addon
            if abs(actual - s_direct) <= tol_for(s_direct):
                return {
                    "matched": False,
                    "unit_multiplier_mismatch": True,
                    "expected": str(s_direct),
                    "actual": str(actual),
                    "delta": str(actual - exp_a),
                }

    return {
        "matched": False,
        "unit_multiplier_mismatch": False,
        "expected": str(exp_a),
        "actual": str(actual),
        "delta": str(actual - exp_a),
    }


def inspect_bim_rim_column_swap(
    rows: Sequence[tuple[int, Mapping[int, str]]],
    header_map: Mapping[int, str],
    header_texts: Mapping[int, str],
    disambig_cfg: Mapping[str, Sequence[str]],
    *,
    skip_rows: Sequence[int] = (),
    tolerance: Decimal = Decimal("0.02"),
) -> tuple[dict[int, str], str | None, list[VerificationDiagnostic]]:
    """Checks 12-col BIM vs RIM swaps among cost_coeff/total_base/index_value/price."""
    resolved = dict(header_map)
    role_to_col = {role: col for col, role in resolved.items()}
    diagnostics: list[VerificationDiagnostic] = []

    qty_col = role_to_col.get("qty")
    p_base_col = role_to_col.get("price_base")
    t_curr_col = role_to_col.get("total")
    if qty_col is None or p_base_col is None or t_curr_col is None:
        return resolved, None, diagnostics

    swap_roles = ("cost_coeff", "total_base", "index_value", "price")
    role_cols = {r: role_to_col[r] for r in swap_roles if r in role_to_col}
    if len(role_cols) < 2:
        return resolved, None, diagnostics

    col_set = sorted(role_cols.values())
    skip = set(skip_rows)
    sample_rows: list[Mapping[int, Decimal]] = []
    for r, row in rows:
        if r in skip:
            continue
        nums: dict[int, Decimal] = {}
        for c, txt in row.items():
            val = parse_decimal_exact(txt)
            if val is not None:
                nums[c] = val
        if qty_col in nums and p_base_col in nums and t_curr_col in nums:
            sample_rows.append(nums)
        if len(sample_rows) >= 10:
            break

    if not sample_rows:
        return resolved, None, diagnostics

    bim_scores: list[tuple[int, int, int, int]] = []  # (score, c_coeff, c_tbase, c_idx)
    rim_scores: list[tuple[int, int, int, int]] = []  # (score, c_idx, c_pcurr, c_coeff)

    for c_a in col_set:
        for c_b in col_set:
            if c_b == c_a:
                continue
            for c_c in col_set:
                if c_c in (c_a, c_b):
                    continue
                b_ok = 0
                b_checked = 0
                r_ok = 0
                r_checked = 0
                for nums in sample_rows:
                    if c_a in nums and c_b in nums and c_c in nums:
                        q = nums[qty_col]
                        pb = nums[p_base_col]
                        tc = nums[t_curr_col]
                        b_checked += 1
                        tb_exp = round_money(q * pb * nums[c_a])
                        tb_act = round_money(nums[c_b])
                        tc_exp = round_money(tb_act * nums[c_c])
                        if abs(tb_exp - tb_act) <= tolerance and abs(tc_exp - round_money(tc)) <= tolerance:
                            b_ok += 1
                        else:
                            # Canonical per-unit 12-col BIM variant: col9=pb, col10=idx, col11=pc, col12=qty*pc.
                            pc_bim = round_money(nums[c_a] * nums[c_b])
                            tc_bim = round_money(q * pc_bim)
                            if (
                                abs(nums[c_a] - pb) <= tolerance
                                and abs(pc_bim - round_money(nums[c_c])) <= tolerance
                                and abs(tc_bim - round_money(tc)) <= tolerance
                            ):
                                b_ok += 1

                        r_checked += 1
                        pc_exp = round_money(pb * nums[c_a])
                        pc_act = round_money(nums[c_b])
                        tc_rim = round_money(q * pc_act * nums[c_c])
                        if abs(pc_exp - pc_act) <= tolerance and abs(tc_rim - round_money(tc)) <= tolerance:
                            r_ok += 1
                if b_checked > 0 and b_ok > 0:
                    bim_scores.append((b_ok, c_a, c_b, c_c))
                if r_checked > 0 and r_ok > 0:
                    rim_scores.append((r_ok, c_a, c_b, c_c))

    bim_best = max(bim_scores, key=lambda t: t[0]) if bim_scores else (0, -1, -1, -1)
    rim_best = max(rim_scores, key=lambda t: t[0]) if rim_scores else (0, -1, -1, -1)

    if bim_best[0] == 0 and rim_best[0] == 0:
        return resolved, None, diagnostics

    bim_col9_toks = tuple(norm_text(t) for t in disambig_cfg.get("bim_col9_tokens", ()))
    rim_col9_toks = tuple(norm_text(t) for t in disambig_cfg.get("rim_col9_tokens", ()))
    rim_col10_toks = tuple(norm_text(t) for t in disambig_cfg.get("rim_col10_tokens", ()))

    first_col = col_set[0]
    first_hdr = norm_text(header_texts.get(first_col, ""))
    second_hdr = norm_text(header_texts.get(col_set[1], "")) if len(col_set) > 1 else ""
    hdr_says_bim = any(t and t in first_hdr for t in bim_col9_toks)
    hdr_says_rim = any(t and t in first_hdr for t in rim_col9_toks) or any(
        t and t in second_hdr for t in rim_col10_toks
    )

    if bim_best[0] == rim_best[0]:
        diagnostics.append(
            VerificationDiagnostic(
                code="column10_ambiguous_arithmetic",
                level=1,
                severity="warning",
                message="Арифметика не позволяет однозначно разделить БИМ и РИМ для колонок 9–11.",
                non_reaskable=False,
            )
        )
        return resolved, None, diagnostics

    chosen_mode = "base_index" if bim_best[0] > rim_best[0] else "resource_index"
    if (chosen_mode == "base_index" and hdr_says_rim and not hdr_says_bim) or (
        chosen_mode == "resource_index" and hdr_says_bim and not hdr_says_rim
    ):
        diagnostics.append(
            VerificationDiagnostic(
                code="column10_header_arithmetic_conflict",
                level=1,
                severity="warning",
                message=f"Подписи шапки противоречат арифметике колонок 9–11 ({chosen_mode}).",
                non_reaskable=False,
            )
        )

    if chosen_mode == "base_index":
        _, c_coeff, c_tbase, c_idx = bim_best
        target_map = {c_coeff: "cost_coeff", c_tbase: "total_base", c_idx: "index_value"}
    else:
        _, c_idx, c_pcurr, c_coeff = rim_best
        target_map = {c_idx: "index_value", c_pcurr: "price", c_coeff: "cost_coeff"}

    changed = any(resolved.get(col) != role for col, role in target_map.items())
    if changed:
        for col, role in target_map.items():
            resolved[col] = role
        diagnostics.append(
            VerificationDiagnostic(
                code="column10_swap_corrected",
                level=1,
                severity="info",
                message=f"Колонки 9–11 переставлены по арифметической проверке ({chosen_mode}).",
                non_reaskable=True,
            )
        )

    return resolved, chosen_mode, diagnostics


def _primary_numeric(text: str | None) -> Decimal | None:
    if text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    if "\n" in raw or "\r" in raw:
        raw = raw.splitlines()[0].strip()
    elif " / " in raw:
        left, right = raw.split(" / ", 1)
        if parse_decimal_exact(left.strip()) is not None and parse_decimal_exact(right.strip()) is not None:
            raw = left.strip()
    return parse_decimal_exact(raw)


def inspect_mds_81_35_column_swap(
    rows: Sequence[tuple[int, Mapping[int, str]]],
    header_map: Mapping[int, str],
    header_texts: Mapping[int, str],
    disambig_cfg: Mapping[str, Sequence[str]] | None = None,
    *,
    skip_rows: Sequence[int] = (),
    tolerance: Decimal = Decimal("0.02"),
) -> tuple[dict[int, str], bool, list[VerificationDiagnostic]]:
    """Detect and swap 11-column MDS 81-35 gr. 6 <-> gr. 7 (0-based cols 5 <-> 6) via exact Decimal."""
    resolved = dict(header_map)
    role_to_col = {role: col for col, role in resolved.items()}
    diagnostics: list[VerificationDiagnostic] = []
    if 5 not in resolved or 6 not in resolved:
        return resolved, False, diagnostics
    qty_col = role_to_col.get("qty")
    tot_col = role_to_col.get("total_base") if "total_base" in role_to_col else role_to_col.get("total")
    if qty_col is None or tot_col is None or qty_col in (5, 6) or tot_col in (5, 6):
        return resolved, False, diagnostics
    if max(resolved.keys(), default=0) > 12:
        return resolved, False, diagnostics

    skip = set(skip_rows)
    fit_cur = 0
    fit_swapped = 0
    checked = 0
    for r, row in rows:
        if r in skip:
            continue
        q = _primary_numeric(row.get(qty_col))
        c6 = _primary_numeric(row.get(5))
        c7 = _primary_numeric(row.get(6))
        tot = _primary_numeric(row.get(tot_col))
        if q is None or c6 is None or c7 is None or tot is None:
            continue
        checked += 1
        if abs(round_money(q * c6) - round_money(tot)) <= tolerance:
            fit_cur += 1
        if abs(round_money(q * c7) - round_money(tot)) <= tolerance:
            fit_swapped += 1
        if checked >= 15:
            break

    if checked == 0 or fit_swapped <= fit_cur:
        return resolved, False, diagnostics

    cfg = disambig_cfg or {}
    col6_toks = tuple(norm_text(t) for t in cfg.get("col6_unit_tokens", ()))
    h5 = norm_text(header_texts.get(5, ""))
    h6 = norm_text(header_texts.get(6, ""))
    if col6_toks and any(t in h5 for t in col6_toks) and not any(t in h6 for t in col6_toks):
        diagnostics.append(
            VerificationDiagnostic(
                code="mds_column_6_7_header_arithmetic_conflict",
                level=1,
                severity="warning",
                message="Подписи граф 6 и 7 (МДС 81-35) противоречат арифметике: gr.7 * qty == total.",
                non_reaskable=False,
            )
        )
    resolved[5], resolved[6] = resolved[6], resolved[5]
    diagnostics.append(
        VerificationDiagnostic(
            code="mds_column_6_7_swap_corrected",
            level=1,
            severity="info",
            message="Графы 6 и 7 формы МДС 81-35 переставлены по арифметической проверке.",
            non_reaskable=True,
        )
    )
    return resolved, True, diagnostics
