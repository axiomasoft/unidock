"""Shared constants, diagnostics, factor helpers, and whole-ruble detection for estimate verification."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from adapters.extensions.lexers import norm_text
from adapters.extensions.structural import parse_decimal_exact
from adapters.extensions.verification_base import VerificationDiagnostic

PENNY = Decimal("0.01")
ZERO = Decimal("0")
ONE = Decimal("1")
THOUSAND = Decimal("1000")

NON_TOTAL_KINDS = frozenset(
    {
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
    }
)

__all__ = [
    "NON_TOTAL_KINDS",
    "ONE",
    "PENNY",
    "THOUSAND",
    "VerificationDiagnostic",
    "ZERO",
    "collect_equipment_addon",
    "collect_item_factors",
    "detect_whole_ruble_mode",
    "norm_text",
    "round_money",
    "total_amount_raw",
]


def round_money(val: Decimal) -> Decimal:
    return val.quantize(PENNY, rounding=ROUND_HALF_UP)


def total_amount_raw(node: Mapping[str, Any]) -> Any:
    return node.get("amount") if node.get("amount") is not None else node.get("value")


def collect_item_factors(item: Mapping[str, Any]) -> list[Decimal]:
    """Collects parsed Decimal multiplier factors from `item['attributes']['modifiers']`."""
    factors: list[Decimal] = []
    attrs = item.get("attributes")
    if isinstance(attrs, Mapping):
        for mod in attrs.get("modifiers", ()):
            if isinstance(mod, Mapping) and mod.get("value") is not None:
                val = parse_decimal_exact(str(mod["value"]))
                if val is not None:
                    factors.append(val)
    return factors


def collect_equipment_addon(item: Mapping[str, Any]) -> Decimal | None:
    """Collects equipment transport + ZSR addon cost if present in item attributes."""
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


def detect_whole_ruble_mode(
    items: Sequence[Mapping[str, Any]],
    *,
    min_rows: int = 5,
    ratio: Decimal = Decimal("0.9"),
) -> bool:
    """Detects whole-ruble printed estimates (>= 90% of >= 5 item totals are integers)."""
    ratio_dec = ratio if isinstance(ratio, Decimal) else Decimal(str(ratio))
    total_count = 0
    whole_count = 0
    for it in items:
        if it.get("row_type", "item") != "item":
            continue
        raw = it.get("total_price_curr") if it.get("total_price_curr") is not None else it.get("total")
        val = parse_decimal_exact(str(raw)) if raw is not None else None
        if val is None:
            continue
        total_count += 1
        rounded = round_money(val)
        if rounded == rounded.to_integral_value():
            whole_count += 1
    return total_count >= min_rows and Decimal(whole_count) >= ratio_dec * total_count
