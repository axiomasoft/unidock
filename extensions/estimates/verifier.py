"""4-level exact Decimal verifier for estimates ("estimate as printed", zero regex imports).

Never mutates printed item or total numbers. Produces structured diagnostics, conflict records,
and terminal validation_status across:
  Level 1: row equations (dual rounding A/B, equipment addons, BIM index, unit multiplier, BIM/RIM swap)
  Level 2: section subtotals (with deductible items and returnable exclusions)
  Level 3: authoritative grand total, x1000 scale detection, and all 7 tax regimes (425-FZ 2026)
  Level 4: regulatory audit (Orders 209/pr and 210/pr)
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from adapters.extensions.structural import parse_decimal_exact

from extensions.estimates.units import normalize_unit

_PENNY = Decimal("0.01")
_ZERO = Decimal("0")
_ONE = Decimal("1")
_THOUSAND = Decimal("1000")

_NON_TOTAL_KINDS = frozenset({
    "vat",
    "direct_costs",
    "labor",
    "machinist_salary",
    "materials",
    "machines",
    "equipment",
    "overhead",
    "profit",
    "limited",
    "contingency_reserve",
    "input_vat_compensation",
    "returnable_informational",
})


@dataclass(frozen=True)
class VerificationDiagnostic:
    code: str
    level: int
    severity: str
    message: str
    non_reaskable: bool = False
    row_index: int | None = None
    expected: str | None = None
    actual: str | None = None
    delta: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "level": self.level,
            "severity": self.severity,
            "message": self.message,
            "non_reaskable": self.non_reaskable,
            "row_index": self.row_index,
            "expected": self.expected,
            "actual": self.actual,
            "delta": self.delta,
        }


def _round_money(val: Decimal) -> Decimal:
    return val.quantize(_PENNY, rounding=ROUND_HALF_UP)


def _norm(text: str) -> str:
    return " ".join((text or "").split()).casefold().replace("ё", "е")


def _extract_vat_rate_from_label(label: str, allowed_rates: Sequence[str]) -> str | None:
    low = _norm(label).replace("%", " % ").replace("(", " ").replace(")", " ")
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


def detect_whole_ruble_mode(
    items: Sequence[Mapping[str, Any]],
    *,
    min_rows: int = 5,
    ratio: float = 0.9,
) -> bool:
    """Detects whole-ruble printed estimates (>= 90% of >= 5 item totals are integers)."""
    total_count = 0
    whole_count = 0
    for it in items:
        if it.get("row_type", "item") != "item":
            continue
        raw = it.get("total_price_curr") or it.get("total")
        val = parse_decimal_exact(str(raw)) if raw is not None else None
        if val is None:
            continue
        total_count += 1
        rounded = _round_money(val)
        if rounded == rounded.to_integral_value():
            whole_count += 1
    return total_count >= min_rows and (whole_count / total_count) >= ratio


def _eval_dual_pair(qty: Decimal, price: Decimal, k: Decimal, addon: Decimal) -> tuple[Decimal, Decimal]:
    variant_a = _round_money(qty * price * k) + addon
    unit_scaled = _round_money(price * k)
    variant_b = _round_money(qty * unit_scaled) + addon
    return variant_a, variant_b


def check_dual_rounding_equation(
    quantity: Decimal,
    price: Decimal,
    actual_total: Decimal,
    *,
    factors: Sequence[Decimal] = (),
    unit: str | None = None,
    line_tolerance_rub: Decimal = Decimal("0.02"),
    line_tolerance_pct: Decimal = Decimal("0.001"),
    extra_addon: Decimal | None = None,
    indexed_expected: Decimal | None = None,
    allow_direct_without_addon: bool = False,
    canonical_unit_aliases: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Dual rounding equation check (Variant A vs Variant B) with unit multiplier & BIM support."""
    actual = _round_money(actual_total)
    addon = _round_money(extra_addon) if extra_addon is not None else _ZERO
    k_res = _ONE
    for f in factors:
        k_res *= f
    has_factors = bool(factors)

    def tol_for(expected: Decimal) -> Decimal:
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

    if has_factors or (allow_direct_without_addon and addon != _ZERO):
        direct_raw = _round_money(quantity * price)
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
        idx_rounded = _round_money(indexed_expected)
        if abs(actual - idx_rounded) <= tol_for(idx_rounded):
            return {
                "matched": True,
                "unit_multiplier_mismatch": False,
                "expected": str(idx_rounded),
                "actual": str(actual),
                "delta": str(actual - idx_rounded),
            }

    _, multiplier, _ = normalize_unit(unit, canonical_unit_aliases)
    if multiplier != _ONE and multiplier > _ZERO:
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
            s_direct = _round_money(scaled_qty * price) + addon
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

    # Evaluate BIM vs RIM hypotheses across candidate columns.
    bim_scores: list[tuple[int, int, int, int]] = []  # (score, c_coeff, c_tbase, c_idx)
    rim_scores: list[tuple[int, int, int, int]] = []  # (score, c_idx, c_pcurr, c_coeff)

    for c_a in col_set:
        for c_b in col_set:
            if c_b == c_a:
                continue
            for c_c in col_set:
                if c_c in (c_a, c_b):
                    continue
                # BIM: qty * price_base * coeff == total_base AND total_base * idx == total_curr
                b_ok = 0
                b_checked = 0
                # RIM: price_base * idx == price_curr AND qty * price_curr * coeff == total_curr
                r_ok = 0
                r_checked = 0
                for nums in sample_rows:
                    if c_a in nums and c_b in nums and c_c in nums:
                        q = nums[qty_col]
                        pb = nums[p_base_col]
                        tc = nums[t_curr_col]
                        b_checked += 1
                        tb_exp = _round_money(q * pb * nums[c_a])
                        tb_act = _round_money(nums[c_b])
                        tc_exp = _round_money(tb_act * nums[c_c])
                        if abs(tb_exp - tb_act) <= tolerance and abs(tc_exp - _round_money(tc)) <= tolerance:
                            b_ok += 1

                        r_checked += 1
                        pc_exp = _round_money(pb * nums[c_a])
                        pc_act = _round_money(nums[c_b])
                        tc_rim = _round_money(q * pc_act * nums[c_c])
                        if abs(pc_exp - pc_act) <= tolerance and abs(tc_rim - _round_money(tc)) <= tolerance:
                            r_ok += 1
                if b_checked > 0 and b_ok > 0:
                    bim_scores.append((b_ok, c_a, c_b, c_c))
                if r_checked > 0 and r_ok > 0:
                    rim_scores.append((r_ok, c_a, c_b, c_c))

    bim_best = max(bim_scores, key=lambda t: t[0]) if bim_scores else (0, -1, -1, -1)
    rim_best = max(rim_scores, key=lambda t: t[0]) if rim_scores else (0, -1, -1, -1)

    if bim_best[0] == 0 and rim_best[0] == 0:
        return resolved, None, diagnostics

    # Inspect header labels for explicit BIM/RIM signals.
    bim_col9_toks = tuple(_norm(t) for t in disambig_cfg.get("bim_col9_tokens", ()))
    rim_col9_toks = tuple(_norm(t) for t in disambig_cfg.get("rim_col9_tokens", ()))
    rim_col10_toks = tuple(_norm(t) for t in disambig_cfg.get("rim_col10_tokens", ()))

    first_col = col_set[0]
    first_hdr = _norm(header_texts.get(first_col, ""))
    second_hdr = _norm(header_texts.get(col_set[1], "")) if len(col_set) > 1 else ""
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


def _total_amount_raw(node: Mapping[str, Any]) -> Any:
    return node.get("amount") if node.get("amount") is not None else node.get("value")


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
            raw_val = _total_amount_raw(node)
            val = parse_decimal_exact(str(raw_val)) if raw_val is not None else None
            if val is not None:
                return str(_round_money(val)), kind
    if fallback_total is not None:
        val = parse_decimal_exact(fallback_total)
        if val is not None:
            return str(_round_money(val)), "fallback"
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
    t_val = parse_decimal_exact(str(t_raw)) if t_raw is not None else _ZERO
    z_val = parse_decimal_exact(str(z_raw)) if z_raw is not None else _ZERO
    return (t_val or _ZERO) + (z_val or _ZERO)


def verify_estimate(
    estimate: Mapping[str, Any],
    *,
    policy: Mapping[str, Any] | None = None,
    canonical_unit_aliases: Mapping[str, Sequence[str]] | None = None,
    extra_diagnostics: Sequence[VerificationDiagnostic] = (),
    has_usn_marker: bool = False,
    has_vat_exempt_marker: bool = False,
) -> dict[str, Any]:
    """Runs all 4 deterministic verification levels without mutating printed numbers."""
    cfg = policy or {}
    line_tol_rub = Decimal(str(cfg.get("line_rounding_tolerance_rub", "0.02")))
    line_tol_pct = Decimal(str(cfg.get("line_rounding_tolerance_pct", "0.001")))
    section_tol_pct = Decimal(str(cfg.get("section_tolerance_pct", "0.001")))
    whole_min_rows = int(cfg.get("whole_ruble_min_rows", 5))
    whole_ratio = float(cfg.get("whole_ruble_ratio", 0.9))
    allowed_vat_rates = tuple(str(r) for r in cfg.get("allowed_vat_rates", ("22", "20", "10", "7", "5", "0")))
    order_209_date = str(cfg.get("order_209_effective_date", "2026-10-20"))
    banned_nr_items = {int(x) for x in cfg.get("order_209_banned_nr_items", (109, 110, 112, 113))}
    banned_nr_coeffs = {Decimal(str(x)) for x in cfg.get("order_209_banned_coeffs", ("1.03", "1.15"))}
    sp_min = Decimal(str(cfg.get("order_210_sp_min", "36")))
    sp_max = Decimal(str(cfg.get("order_210_sp_max", "140")))

    items: Sequence[Mapping[str, Any]] = estimate.get("items", ())
    sections: Sequence[Mapping[str, Any]] = estimate.get("sections", ())
    totals: Sequence[Mapping[str, Any]] = estimate.get("totals", ())
    passport: Mapping[str, Any] = estimate.get("passport") or {}
    unit_scale_rub = int(passport.get("unit_scale_rub") or estimate.get("unit_scale_rub") or 1)
    est_id = str(estimate.get("estimate_id", "est_1"))

    diagnostics: list[VerificationDiagnostic] = list(extra_diagnostics)
    conflicts: list[dict[str, Any]] = []

    whole_ruble = detect_whole_ruble_mode(items, min_rows=whole_min_rows, ratio=whole_ratio)
    eff_line_tol_rub = Decimal("1.00") if whole_ruble else line_tol_rub

    # Level 1: row arithmetic (dual rounding A/B, equipment addon, BIM index, unit multiplier)
    item_sum = _ZERO
    has_priced_item = False
    section_sums: dict[str, Decimal] = {}
    section_counts: dict[str, int] = {}

    for it in items:
        row_type = it.get("row_type", "item")
        if row_type != "item":
            continue
        ridx = it.get("row_index", it.get("row"))
        total_raw = it.get("total_price_curr") if it.get("total_price_curr") is not None else it.get("total")
        total_dec = parse_decimal_exact(str(total_raw)) if total_raw is not None else None
        is_deductible = bool(it.get("is_deductible", False))
        signed_total: Decimal | None = None
        if total_dec is not None:
            has_priced_item = True
            signed_total = -abs(total_dec) if is_deductible and total_dec > _ZERO else total_dec
            item_sum += _round_money(signed_total)
            sec_id = it.get("section_id")
            if isinstance(sec_id, str) and sec_id:
                section_sums[sec_id] = section_sums.get(sec_id, _ZERO) + _round_money(signed_total)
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
            # Verify printed row equation using absolute magnitude for deductible markers when printed positive.
            target_total = abs(total_dec) if (is_deductible and qty_dec > _ZERO and price_dec > _ZERO and total_dec > _ZERO) else total_dec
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

    # Level 2: section subtotals (parent sections include descendant subsections)
    children_by_parent: dict[str, list[str]] = {}
    for sec in sections:
        sid = str(sec.get("section_id", ""))
        pid = sec.get("parent_id")
        if isinstance(pid, str) and pid:
            children_by_parent.setdefault(pid, []).append(sid)

    def rollup_section(sid: str, seen: set[str] | None = None) -> tuple[Decimal, int]:
        visited = set() if seen is None else seen
        if sid in visited:
            return _ZERO, 0
        visited.add(sid)
        total_val = section_sums.get(sid, _ZERO)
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
        comp = _round_money(raw_comp)
        section_computed[sec_id] = str(comp)
        decl_raw = sec.get("declared_subtotal")
        decl_dec = parse_decimal_exact(str(decl_raw)) if decl_raw is not None else None
        if decl_dec is not None and total_cnt > 0:
            decl_r = _round_money(decl_dec)
            sec_tol = max(Decimal("0.05") * total_cnt, abs(decl_r) * section_tol_pct)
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

    # Level 3: authoritative total_amount, x1000 scale, returnables & 7 tax regimes (425-FZ 2026)
    fallback_total = estimate.get("total_amount") if estimate.get("total_amount") is not None else estimate.get("grand_total")
    auth_total, auth_kind = resolve_authoritative_grand_total(totals, fallback_total)
    subtotal_no_vat_dec: Decimal | None = None
    subtotal_with_comp_dec: Decimal | None = None
    comp_dec: Decimal | None = None
    vat_dec: Decimal | None = None
    returnable_sum = _ZERO

    for node in totals:
        k = node.get("kind")
        raw_val = _total_amount_raw(node)
        v = parse_decimal_exact(str(raw_val)) if raw_val is not None else None
        if v is None:
            continue
        vr = _round_money(v)
        if k == "subtotal_no_vat":
            subtotal_no_vat_dec = vr
        elif k == "subtotal_with_compensation":
            subtotal_with_comp_dec = vr
        elif k == "input_vat_compensation":
            comp_dec = vr
        elif k == "vat":
            vat_dec = vr
        elif k == "returnable_informational":
            returnable_sum += vr

    scale_thousand_detected = False
    pre_tax_target: Decimal | None = subtotal_no_vat_dec
    if pre_tax_target is None and vat_dec is None and comp_dec is None and auth_total is not None:
        pre_tax_target = Decimal(auth_total)

    if has_priced_item and pre_tax_target is not None:
        item_sum_r = _round_money(item_sum)
        gt_tol = max(Decimal("0.05"), Decimal("0.01") * max(1, len(items)), abs(pre_tax_target) * section_tol_pct)
        if abs(item_sum_r - pre_tax_target) > gt_tol:
            scaled_div = _round_money(item_sum_r / _THOUSAND)
            scaled_mul = _round_money(item_sum_r * _THOUSAND)
            tol_k = max(Decimal("0.05"), abs(pre_tax_target) * section_tol_pct)
            if unit_scale_rub == 1000 and (
                abs(scaled_div - pre_tax_target) <= tol_k or abs(scaled_mul - pre_tax_target) <= tol_k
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
            comp_dec = _round_money(parsed_comp)

    grand_total_dec = Decimal(auth_total) if auth_total is not None else None
    if tax_regime in ("usn_vat_5", "usn_vat_7") and resolved_vat_rate is not None:
        base_no_vat = subtotal_no_vat_dec if subtotal_no_vat_dec is not None else (_round_money(item_sum) if has_priced_item else None)
        if base_no_vat is not None and comp_dec is not None:
            expected_base_with_comp = base_no_vat + comp_dec
            if subtotal_with_comp_dec is not None:
                tol_c = max(Decimal("0.05"), abs(subtotal_with_comp_dec) * section_tol_pct)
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
                exp_vat = _round_money(vat_base * Decimal(resolved_vat_rate) / Decimal("100"))
                tol_v = max(Decimal("0.05"), abs(vat_dec) * section_tol_pct)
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
        vat_base = subtotal_no_vat_dec if subtotal_no_vat_dec is not None else (_round_money(item_sum) if has_priced_item else None)
        if vat_base is not None and vat_dec is not None:
            exp_vat = _round_money(vat_base * Decimal(resolved_vat_rate) / Decimal("100"))
            tol_v = max(Decimal("0.05"), abs(vat_dec) * section_tol_pct)
            if abs(vat_dec - exp_vat) > tol_v:
                # Check if returnables were erroneously subtracted from VAT base.
                if returnable_sum > _ZERO:
                    vat_no_ret = _round_money((vat_base - returnable_sum) * Decimal(resolved_vat_rate) / Decimal("100"))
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
                tol_gt = max(Decimal("0.05"), abs(grand_total_dec) * section_tol_pct)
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
        base_no_vat = subtotal_no_vat_dec if subtotal_no_vat_dec is not None else (_round_money(item_sum) if has_priced_item else None)
        if base_no_vat is not None and comp_dec is not None and grand_total_dec is not None and auth_kind == "grand_total":
            exp_gt = base_no_vat + comp_dec
            tol_gt = max(Decimal("0.05"), abs(grand_total_dec) * section_tol_pct)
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

    # Level 4: Regulatory audit 2026 (Orders 209/pr and 210/pr)
    frsn_date = passport.get("frsn_date")
    order_209_active = frsn_date is None or str(frsn_date) >= order_209_date
    order_210_active = frsn_date is not None and str(frsn_date) >= order_209_date

    for it in items:
        if it.get("row_type", "item") != "item":
            continue
        attrs = it.get("attributes") if isinstance(it.get("attributes"), Mapping) else {}
        nr_sp = attrs.get("nr_sp") if isinstance(attrs.get("nr_sp"), Mapping) else (
            it.get("nr_sp") if isinstance(it.get("nr_sp"), Mapping) else {}
        )
        if not attrs and not nr_sp:
            continue
        ridx = it.get("row_index", it.get("row"))
        nr_item = nr_sp.get("nr_table_item") if nr_sp.get("nr_table_item") is not None else attrs.get("nr_table_item")
        if order_209_active and isinstance(nr_item, int) and nr_item in banned_nr_items:
            candidates: list[Decimal] = []
            nr_coeff_raw = nr_sp.get("nr_coeff") if nr_sp.get("nr_coeff") is not None else attrs.get("nr_coeff")
            if nr_coeff_raw is not None:
                c = parse_decimal_exact(str(nr_coeff_raw))
                if c is not None:
                    candidates.append(c)
            for mod in attrs.get("modifiers", ()):
                if isinstance(mod, Mapping) and mod.get("value") is not None:
                    c = parse_decimal_exact(str(mod["value"]))
                    if c is not None:
                        candidates.append(c)
            for c_val in candidates:
                if c_val in banned_nr_coeffs:
                    diagnostics.append(
                        VerificationDiagnostic(
                            code="audit_209_pr_banned_coeff",
                            level=4,
                            severity="warning",
                            message=f"Аудит 209/пр (п. 27.1 812/пр): коэффициент K={c_val} запрещён для п. {nr_item} таблицы НР.",
                            non_reaskable=True,
                            row_index=ridx if isinstance(ridx, int) else None,
                            actual=str(c_val),
                        )
                    )
                    break

        sp_raw = nr_sp.get("sp_rate_base") if nr_sp.get("sp_rate_base") is not None else attrs.get("sp_rate_base")
        if order_210_active and sp_raw is not None:
            sp_val = parse_decimal_exact(str(sp_raw))
            if sp_val is not None and (sp_val < sp_min or sp_val > sp_max):
                diagnostics.append(
                    VerificationDiagnostic(
                        code="audit_210_pr_sp_range",
                        level=4,
                        severity="warning",
                        message=f"Аудит 210/пр: ставка СП {sp_val}% выходит за допустимый диапазон {sp_min}%–{sp_max}%.",
                        non_reaskable=True,
                        row_index=ridx if isinstance(ridx, int) else None,
                        actual=str(sp_val),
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

    return {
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
    }
