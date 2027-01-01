"""NR/SP (812/пр & 774/пр) dual-rounding, cost breakdown, position gaps, and USN compensation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from adapters.extensions.structural import parse_decimal_exact

from extensions.estimates.contracts.manifest import infer_missing_positions
from extensions.estimates.verification.models import (
    ONE,
    ZERO,
    VerificationDiagnostic,
    round_money,
    total_amount_raw,
)
from extensions.estimates.verification.rules_registry import VerificationPolicy

_HUNDRED = Decimal("100")


def _dec(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        return raw
    return parse_decimal_exact(str(raw))


def _dual_nr_sp_match(
    fot: Decimal,
    amount: Decimal,
    *,
    rate_base: Decimal | None,
    coeff: Decimal | None,
    rate_applied: Decimal | None,
    tolerance: Decimal,
) -> tuple[bool, Decimal, Decimal]:
    """Compare NR/SP amount against Mode A (rounded rate) and Mode B (unrounded rate)."""
    actual = round_money(amount)
    candidates: list[Decimal] = []
    if rate_base is not None:
        k = coeff if coeff is not None else ONE
        # Mode A: round intermediate rate to integer (per 812/пр / 774/пр), then apply to FOT.
        rate_a = (rate_base * k).quantize(ONE, rounding=ROUND_HALF_UP)
        candidates.append(round_money(fot * rate_a / _HUNDRED))
        # Mode B: unrounded intermediate product, rounded once at money stage.
        candidates.append(round_money(fot * rate_base * k / _HUNDRED))
        # Also allow 2-decimal rounded rate variant used by some legacy software exports.
        rate_a2 = (rate_base * k).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        candidates.append(round_money(fot * rate_a2 / _HUNDRED))
    if rate_applied is not None:
        candidates.append(round_money(fot * rate_applied / _HUNDRED))
    if not candidates:
        return True, actual, ZERO
    for exp in candidates:
        if abs(actual - exp) <= tolerance:
            return True, exp, actual - exp
    best = min(candidates, key=lambda c: abs(actual - c))
    return False, best, actual - best


def verify_item_nr_sp(
    items: Sequence[Mapping[str, Any]],
    policy: VerificationPolicy,
) -> list[VerificationDiagnostic]:
    """Verify NR (812/пр) and SP (774/пр) calculations under dual rounding Modes A and B."""
    diags: list[VerificationDiagnostic] = []
    tol = max(policy.line_rounding_tolerance_rub, Decimal("0.02"))
    for it in items:
        if it.get("row_type", "item") != "item":
            continue
        raw_attrs = it.get("attributes")
        attrs = raw_attrs if isinstance(raw_attrs, Mapping) else {}
        raw_nr_sp = attrs.get("nr_sp")
        nr_sp = raw_nr_sp if isinstance(raw_nr_sp, Mapping) else {}
        if not nr_sp:
            continue
        fot = _dec(nr_sp.get("fot_curr"))
        if fot is None or fot <= ZERO:
            continue
        ridx = it.get("row_index") if isinstance(it.get("row_index"), int) else None
        checks = (
            ("nr", "812/пр", "nr_amount", "nr_rate_base", "nr_coeff", "nr_rate_applied"),
            ("sp", "774/пр", "sp_amount", "sp_rate_base", "sp_coeff", "sp_rate_applied"),
        )
        for prefix, order_ref, amt_k, base_k, coeff_k, app_k in checks:
            amt = _dec(nr_sp.get(amt_k))
            r_base = _dec(nr_sp.get(base_k))
            r_app = _dec(nr_sp.get(app_k))
            if amt is None or (r_base is None and r_app is None):
                continue
            ok, exp, delta = _dual_nr_sp_match(
                fot, amt, rate_base=r_base, coeff=_dec(nr_sp.get(coeff_k)), rate_applied=r_app, tolerance=tol
            )
            if not ok:
                diags.append(
                    VerificationDiagnostic(
                        code=f"{prefix}_calculation_mismatch",
                        level=1,
                        severity="error",
                        message=f"Позиция {ridx} ({order_ref}): {prefix.upper()}={round_money(amt)}, ожидалось {exp} (режимы A/B).",
                        non_reaskable=False,
                        row_index=ridx,
                        expected=str(exp),
                        actual=str(round_money(amt)),
                        delta=str(delta),
                    )
                )
    return diags


def verify_item_cost_breakdown(
    items: Sequence[Mapping[str, Any]],
    policy: VerificationPolicy,
) -> list[VerificationDiagnostic]:
    """Verify item-level cost breakdown consistency (zpm <= em, ozp + em + mat == direct_costs)."""
    diags: list[VerificationDiagnostic] = []
    tol = max(policy.line_rounding_tolerance_rub, Decimal("0.02"))
    for it in items:
        if it.get("row_type", "item") != "item":
            continue
        raw_attrs = it.get("attributes")
        attrs = raw_attrs if isinstance(raw_attrs, Mapping) else {}
        raw_cb = attrs.get("cost_breakdown")
        cb = raw_cb if isinstance(raw_cb, Mapping) else {}
        if not cb:
            continue
        ridx = it.get("row_index") if isinstance(it.get("row_index"), int) else None
        em = _dec(cb.get("em_curr"))
        zpm = _dec(cb.get("zpm_curr"))
        if em is not None and zpm is not None and zpm > em + tol:
            diags.append(
                VerificationDiagnostic(
                    code="zpm_exceeds_em",
                    level=1,
                    severity="error",
                    message=f"Позиция {ridx}: ЗПМ ({zpm}) превышает ЭМ ({em}).",
                    non_reaskable=False,
                    row_index=ridx,
                    expected=str(em),
                    actual=str(zpm),
                    delta=str(zpm - em),
                )
            )
        ozp = _dec(cb.get("ozp_curr"))
        mat = _dec(cb.get("mat_curr"))
        dc = _dec(cb.get("direct_costs_curr"))
        if dc is not None and ozp is not None and em is not None and mat is not None:
            exp_dc = round_money(ozp + em + mat)
            if abs(round_money(dc) - exp_dc) > tol:
                diags.append(
                    VerificationDiagnostic(
                        code="item_direct_costs_mismatch",
                        level=1,
                        severity="error",
                        message=f"Позиция {ridx}: ПЗ ({dc}) != ОЗП + ЭМ + Мат ({exp_dc}).",
                        non_reaskable=False,
                        row_index=ridx,
                        expected=str(exp_dc),
                        actual=str(round_money(dc)),
                        delta=str(round_money(dc) - exp_dc),
                    )
                )
        raw_nr_sp = attrs.get("nr_sp")
        nr_sp = raw_nr_sp if isinstance(raw_nr_sp, Mapping) else {}
        nr_amt = _dec(nr_sp.get("nr_amount"))
        sp_amt = _dec(nr_sp.get("sp_amount"))
        tot = _dec(it.get("total_price_curr"))
        if dc is not None and nr_amt is not None and sp_amt is not None and tot is not None:
            exp_tot = round_money(dc + nr_amt + sp_amt)
            if abs(round_money(tot) - exp_tot) > tol:
                diags.append(
                    VerificationDiagnostic(
                        code="item_cost_breakdown_mismatch",
                        level=1,
                        severity="error",
                        message=f"Позиция {ridx}: всего ({tot}) != ПЗ + НР + СП ({exp_tot}).",
                        non_reaskable=False,
                        row_index=ridx,
                        expected=str(exp_tot),
                        actual=str(round_money(tot)),
                        delta=str(round_money(tot) - exp_tot),
                    )
                )
    return diags


def _extract_top_position_int(raw: Any) -> int | None:
    if raw is None:
        return None
    text = str(raw).strip()
    for prefix in ("поз.", "поз", "№"):
        if text.casefold().startswith(prefix):
            text = text[len(prefix) :].strip()
    if not text:
        return None
    digits: list[str] = []
    for ch in text:
        if ch.isascii() and ch.isdigit():
            digits.append(ch)
        elif ch in (".", "/", "-", " ") and digits:
            break
        else:
            return None
    if not digits:
        return None
    val = int("".join(digits))
    return val if val >= 1 else None


def verify_position_sequence(items: Sequence[Mapping[str, Any]]) -> tuple[list[VerificationDiagnostic], list[str]]:
    """Detect missing integers and duplicate position numbers across estimate items."""
    diags: list[VerificationDiagnostic] = []
    seen_exact: set[str] = set()
    dup_exact: list[str] = []
    int_positions: set[int] = set()
    for it in items:
        if it.get("row_type", "item") != "item":
            continue
        raw_pos = it.get("source_position_number")
        if raw_pos is None:
            continue
        s_pos = str(raw_pos).strip()
        if not s_pos:
            continue
        if s_pos in seen_exact:
            dup_exact.append(s_pos)
        else:
            seen_exact.add(s_pos)
        top_int = _extract_top_position_int(s_pos)
        if top_int is not None:
            int_positions.add(top_int)

    missing = infer_missing_positions(int_positions, len(items))
    if missing is None:
        missing = []
        diags.append(
            VerificationDiagnostic(
                code="position_sequence_unverified",
                level=2,
                severity="warning",
                message="Нумерация не подтверждает непрерывный ряд позиций.",
                non_reaskable=True,
            )
        )
    elif missing:
        diags.append(
            VerificationDiagnostic(
                code="position_number_gap",
                level=2,
                severity="warning",
                message=f"Пропущены номера позиций: {', '.join(missing[:20])}.",
                non_reaskable=False,
                expected=str(max(int_positions)),
                actual=str(len(int_positions)),
            )
        )
    if dup_exact:
        diags.append(
            VerificationDiagnostic(
                code="position_number_duplicate",
                level=2,
                severity="warning",
                message=f"Повторяющиеся номера позиций: {', '.join(sorted(set(dup_exact))[:20])}.",
                non_reaskable=False,
            )
        )
    return diags, missing


@dataclass(frozen=True)
class UsnCompensationResult:
    material_cost: Decimal
    machines_net_cost: Decimal
    nr_base_share: Decimal
    sp_base_share: Decimal
    equipment_cost: Decimal
    taxable_base: Decimal
    input_vat_rate: Decimal
    computed_compensation: Decimal

    def to_dict(self) -> dict[str, str]:
        return {
            "material_cost": str(self.material_cost),
            "machines_net_cost": str(self.machines_net_cost),
            "nr_base_share": str(self.nr_base_share),
            "sp_base_share": str(self.sp_base_share),
            "equipment_cost": str(self.equipment_cost),
            "taxable_base": str(self.taxable_base),
            "input_vat_rate": str(self.input_vat_rate),
            "computed_compensation": str(self.computed_compensation),
        }


def calculate_usn_input_vat_compensation(
    *,
    materials: Decimal | str = ZERO,
    machines: Decimal | str = ZERO,
    machinist_salary: Decimal | str = ZERO,
    overhead: Decimal | str = ZERO,
    profit: Decimal | str = ZERO,
    equipment: Decimal | str = ZERO,
    policy: VerificationPolicy | None = None,
) -> UsnCompensationResult:
    """Exact Decimal calculator for USN input VAT compensation (Method 421/пр + 425-FZ)."""
    pol = policy or VerificationPolicy()
    mat = round_money(Decimal(str(materials)))
    mch = round_money(Decimal(str(machines)))
    zpm = round_money(Decimal(str(machinist_salary)))
    ovh = round_money(Decimal(str(overhead)))
    prf = round_money(Decimal(str(profit)))
    eqp = round_money(Decimal(str(equipment)))
    mch_net = max(ZERO, mch - zpm)
    nr_share = round_money(ovh * pol.usn_compensation_nr_share)
    sp_share = round_money(prf * pol.usn_compensation_sp_share)
    base = round_money(mat + mch_net + nr_share + sp_share + eqp)
    comp = round_money(base * pol.usn_input_vat_rate)
    return UsnCompensationResult(
        material_cost=mat,
        machines_net_cost=mch_net,
        nr_base_share=nr_share,
        sp_base_share=sp_share,
        equipment_cost=eqp,
        taxable_base=base,
        input_vat_rate=pol.usn_input_vat_rate,
        computed_compensation=comp,
    )


def verify_usn_compensation(
    totals: Sequence[Mapping[str, Any]],
    passport: Mapping[str, Any],
    policy: VerificationPolicy,
    tax_regime: str | None,
) -> list[VerificationDiagnostic]:
    """Verify printed USN input VAT compensation when component totals are present."""
    if not (tax_regime and tax_regime.startswith("usn")):
        return []
    by_kind: dict[str, Decimal] = {}
    for node in totals:
        k = str(node.get("kind") or "")
        v = _dec(total_amount_raw(node))
        if k and v is not None:
            by_kind[k] = by_kind.get(k, ZERO) + round_money(v)
    declared = by_kind.get("input_vat_compensation")
    if declared is None:
        declared = _dec(passport.get("input_vat_compensation_amount"))
    if declared is None:
        return []
    has_components = any(k in by_kind for k in ("materials", "machines", "overhead", "profit", "equipment"))
    if not has_components:
        return []
    with_eq = calculate_usn_input_vat_compensation(
        materials=by_kind.get("materials", ZERO),
        machines=by_kind.get("machines", ZERO),
        machinist_salary=by_kind.get("machinist_salary", ZERO),
        overhead=by_kind.get("overhead", ZERO),
        profit=by_kind.get("profit", ZERO),
        equipment=by_kind.get("equipment", ZERO),
        policy=policy,
    )
    without_eq = calculate_usn_input_vat_compensation(
        materials=by_kind.get("materials", ZERO),
        machines=by_kind.get("machines", ZERO),
        machinist_salary=by_kind.get("machinist_salary", ZERO),
        overhead=by_kind.get("overhead", ZERO),
        profit=by_kind.get("profit", ZERO),
        equipment=ZERO,
        policy=policy,
    )
    tol = max(policy.line_rounding_tolerance_rub, Decimal("0.05"))
    decl_r = round_money(declared)
    if abs(decl_r - with_eq.computed_compensation) <= tol or abs(decl_r - without_eq.computed_compensation) <= tol:
        return []
    return [
        VerificationDiagnostic(
            code="usn_input_vat_compensation_mismatch",
            level=3,
            severity="error",
            message=(
                f"Компенсация входного НДС при УСН: напечатано {decl_r}, "
                f"расчёт {with_eq.computed_compensation} (без обор.: {without_eq.computed_compensation})."
            ),
            non_reaskable=False,
            expected=str(with_eq.computed_compensation),
            actual=str(decl_r),
            delta=str(decl_r - with_eq.computed_compensation),
        )
    ]
