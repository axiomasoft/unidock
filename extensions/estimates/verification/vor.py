"""Level 4 VOR (Bill of Quantities) verifier: zero-price rule, formulas, and LSR volume checks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from adapters.extensions.structural import parse_decimal_exact
from extensions.estimates.normalization.units import normalize_unit
from extensions.estimates.verification.formula_eval import evaluate_quantity_formula
from extensions.estimates.verification.models import ZERO, VerificationDiagnostic, norm_text, total_amount_raw

_FORBIDDEN_PRICE_FIELDS = (
    "unit_price_base",
    "unit_price_curr",
    "total_price_base",
    "total_price_curr",
    "price",
    "total",
    "fot_curr",
    "nr_amount",
    "sp_amount",
)
_SURCHARGE_FIELDS = ("equipment_transport_cost", "equipment_zsr_cost")
_RES_PRICE_FIELDS = ("price_base", "price_curr", "total_base", "total_curr")
_RES_SURCHARGE_FIELDS = ("transport_cost", "zsr_cost")


def _row_name_prefix(name: str, length: int = 40) -> str:
    return norm_text(name)[:length]


def _has_nonzero_decimal(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    val = parse_decimal_exact(str(raw))
    if val is None or val == ZERO:
        return None
    return val


def _row_attr(row: Mapping[str, Any], key: str) -> Any:
    if row.get(key) is not None:
        return row.get(key)
    attrs = row.get("attributes")
    if isinstance(attrs, Mapping):
        return attrs.get(key)
    return None


def _check_forbidden_prices(
    estimate: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
) -> list[VerificationDiagnostic]:
    diags: list[VerificationDiagnostic] = []
    tot_amt = estimate.get("total_amount")
    if tot_amt is not None and parse_decimal_exact(str(tot_amt)) is not None:
        diags.append(
            VerificationDiagnostic(
                code="vor_unexpected_price",
                level=4,
                severity="warning",
                message=f"ВОР не должен содержать итоговую стоимость (total_amount={tot_amt}).",
                non_reaskable=True,
                actual=str(tot_amt),
            )
        )
    for node in estimate.get("totals", ()):
        raw_v = total_amount_raw(node)
        if raw_v is not None and parse_decimal_exact(str(raw_v)) is not None:
            diags.append(
                VerificationDiagnostic(
                    code="vor_unexpected_price",
                    level=4,
                    severity="warning",
                    message=f"ВОР (концевик «{node.get('label', '')}») не должен содержать сумму ({raw_v}).",
                    non_reaskable=True,
                    actual=str(raw_v),
                )
            )
    for row in items:
        ridx = row.get("row_index") if isinstance(row.get("row_index"), int) else None
        for field in _FORBIDDEN_PRICE_FIELDS:
            val = row.get(field)
            if val is not None and parse_decimal_exact(str(val)) is not None:
                diags.append(
                    VerificationDiagnostic(
                        code="vor_unexpected_price",
                        level=4,
                        severity="warning",
                        message=f"ВОР (row_index={ridx}) содержит ценовое поле {field}={val}.",
                        non_reaskable=True,
                        row_index=ridx,
                        actual=str(val),
                    )
                )
        for field in _SURCHARGE_FIELDS:
            nz = _has_nonzero_decimal(_row_attr(row, field))
            if nz is not None:
                diags.append(
                    VerificationDiagnostic(
                        code="vor_unexpected_price",
                        level=4,
                        severity="warning",
                        message=f"ВОР (row_index={ridx}) содержит ненулевую доплату {field}={nz}.",
                        non_reaskable=True,
                        row_index=ridx,
                        actual=str(nz),
                    )
                )
        attrs = row.get("attributes")
        if isinstance(attrs, Mapping) and isinstance(attrs.get("ks3_amounts"), Mapping):
            for k, v in attrs["ks3_amounts"].items():
                if v is not None and parse_decimal_exact(str(v)) is not None:
                    diags.append(
                        VerificationDiagnostic(
                            code="vor_unexpected_price",
                            level=4,
                            severity="warning",
                            message=f"ВОР (row_index={ridx}) содержит сумму КС-3 {k}={v}.",
                            non_reaskable=True,
                            row_index=ridx,
                            actual=str(v),
                        )
                    )
        for res in row.get("resources", ()):
            for field in _RES_PRICE_FIELDS:
                val = res.get(field)
                if val is not None and parse_decimal_exact(str(val)) is not None:
                    diags.append(
                        VerificationDiagnostic(
                            code="vor_unexpected_price",
                            level=4,
                            severity="warning",
                            message=f"ВОР (row_index={ridx}, ресурс «{res.get('name', '')}») содержит цену {field}={val}.",
                            non_reaskable=True,
                            row_index=ridx,
                            actual=str(val),
                        )
                    )
            for field in _RES_SURCHARGE_FIELDS:
                nz = _has_nonzero_decimal(res.get(field))
                if nz is not None:
                    diags.append(
                        VerificationDiagnostic(
                            code="vor_unexpected_price",
                            level=4,
                            severity="warning",
                            message=f"ВОР (row_index={ridx}, ресурс «{res.get('name', '')}») содержит {field}={nz}.",
                            non_reaskable=True,
                            row_index=ridx,
                            actual=str(nz),
                        )
                    )
    return diags


def verify_vor(
    estimate: Mapping[str, Any],
    *,
    paired_lsr: Mapping[str, Any] | None = None,
    canonical_unit_aliases: Mapping[str, Sequence[str]] | None = None,
    quantity_tolerance: Decimal = Decimal("0.001"),
) -> list[VerificationDiagnostic]:
    """Run Level-4 VOR verification without producing monetary error false positives."""
    items: Sequence[Mapping[str, Any]] = estimate.get("items") or estimate.get("rows") or ()
    diags = _check_forbidden_prices(estimate, items)

    lsr_by_prefix: dict[str, list[tuple[Decimal, str]]] = {}
    if paired_lsr is not None:
        for lrow in paired_lsr.get("items") or paired_lsr.get("rows") or ():
            if lrow.get("row_type", "item") != "item":
                continue
            q_raw = lrow.get("quantity") if lrow.get("quantity") is not None else lrow.get("qty")
            q_val = parse_decimal_exact(str(q_raw)) if q_raw is not None else None
            if q_val is None:
                continue
            prefix = _row_name_prefix(str(lrow.get("name", "")))
            if not prefix:
                continue
            _, mult, base_u = normalize_unit(lrow.get("unit"), canonical_unit_aliases)
            lsr_by_prefix.setdefault(prefix, []).append((q_val * mult, base_u))

    for row in items:
        if row.get("row_type", "item") != "item":
            continue
        ridx = row.get("row_index") if isinstance(row.get("row_index"), int) else None
        q_raw = row.get("quantity") if row.get("quantity") is not None else row.get("qty")
        qty = parse_decimal_exact(str(q_raw)) if q_raw is not None else None
        formula = _row_attr(row, "vor_formula") or _row_attr(row, "quantity_formula")
        if isinstance(formula, str) and formula.strip():
            ev = evaluate_quantity_formula(formula)
            if not ev.valid or ev.value is None:
                diags.append(
                    VerificationDiagnostic(
                        code="vor_formula_invalid",
                        level=4,
                        severity="warning",
                        message=f"Некорректная формула ВОР (row_index={ridx}): {ev.error_message}",
                        non_reaskable=True,
                        row_index=ridx,
                    )
                )
            elif qty is None:
                diags.append(
                    VerificationDiagnostic(
                        code="vor_missing_quantity",
                        level=4,
                        severity="warning",
                        message=f"ВОР (row_index={ridx}): формула «{formula}» = {ev.value}, но количество отсутствует.",
                        non_reaskable=True,
                        row_index=ridx,
                        expected=str(ev.value),
                    )
                )
            elif abs(qty - ev.value) > quantity_tolerance:
                diags.append(
                    VerificationDiagnostic(
                        code="vor_formula_mismatch",
                        level=4,
                        severity="warning",
                        message=f"Формула ВОР (row_index={ridx}): расчёт «{formula}» = {ev.value} != объёму {qty}.",
                        non_reaskable=True,
                        row_index=ridx,
                        expected=str(ev.value),
                        actual=str(qty),
                        delta=str(qty - ev.value),
                    )
                )

        if qty is None or not lsr_by_prefix:
            continue
        prefix = _row_name_prefix(str(row.get("name", "")))
        matches = lsr_by_prefix.get(prefix)
        if not matches:
            continue
        _, v_mult, v_base = normalize_unit(row.get("unit"), canonical_unit_aliases)
        lsr_units = {u for _, u in matches if u}
        if v_base and lsr_units and v_base not in lsr_units:
            lsr_u = sorted(lsr_units)[0]
            diags.append(
                VerificationDiagnostic(
                    code="vor_lsr_unit_mismatch",
                    level=4,
                    severity="warning",
                    message=f"ВОР↔ЛСР (row_index={ridx}): несовместимые ед. изм. «{v_base}» и «{lsr_u}».",
                    non_reaskable=True,
                    row_index=ridx,
                    expected=lsr_u,
                    actual=v_base,
                )
            )
            continue
        lsr_total = sum((q for q, _ in matches), ZERO)
        vor_scaled = qty * v_mult
        if abs(vor_scaled - lsr_total) > quantity_tolerance:
            diags.append(
                VerificationDiagnostic(
                    code="vor_lsr_volume_mismatch",
                    level=4,
                    severity="warning",
                    message=f"ВОР↔ЛСР (row_index={ridx}): объём ВОР {vor_scaled} != ЛСР {lsr_total}.",
                    non_reaskable=True,
                    row_index=ridx,
                    expected=str(lsr_total),
                    actual=str(vor_scaled),
                    delta=str(vor_scaled - lsr_total),
                )
            )
    return diags
