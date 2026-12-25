"""Shared constants, diagnostics, and whole-ruble detection for estimate verification."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from adapters.extensions.structural import parse_decimal_exact

PENNY = Decimal("0.01")
ZERO = Decimal("0")
ONE = Decimal("1")
THOUSAND = Decimal("1000")

NON_TOTAL_KINDS = frozenset({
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


def round_money(val: Decimal) -> Decimal:
    return val.quantize(PENNY, rounding=ROUND_HALF_UP)


def norm_text(text: str) -> str:
    return " ".join((text or "").split()).casefold().replace("ё", "е")


def total_amount_raw(node: Mapping[str, Any]) -> Any:
    return node.get("amount") if node.get("amount") is not None else node.get("value")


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
