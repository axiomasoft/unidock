"""Pure-Python cell parsers for two-story cells, combined quantity/unit, and multipliers (zero regex)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from adapters.extensions.structural import parse_decimal_exact

from extensions.estimates.normalization.units import canonical_unit_base, normalize_unit

_SPACE_CHARS = (" ", "\u00a0", "\u202f", "\t")
_MUL_CHARS = ("*", "×", "х", "x", "X", "Х")
_TWO_STORY_SEPS = ("\n", "\r\n", "\r")


@dataclass(frozen=True)
class QuantityUnitSplit:
    quantity: Decimal | None
    quantity_raw: str | None
    unit_raw: str | None
    unit_base: str | None
    unit_multiplier: Decimal
    canonical_unit: str
    state: str  # present | zero | empty | absent | gap

    def to_dict(self) -> dict[str, Any]:
        return {
            "quantity": format(self.quantity, "f") if self.quantity is not None else None,
            "quantity_raw": self.quantity_raw,
            "unit_raw": self.unit_raw,
            "unit_base": self.unit_base,
            "unit_multiplier": format(self.unit_multiplier, "f"),
            "canonical_unit": self.canonical_unit,
            "state": self.state,
        }


@dataclass(frozen=True)
class ParsedMultiplier:
    factors: tuple[Decimal, ...]
    product: Decimal | None
    state: str  # present | zero | empty | absent | gap
    raw: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "factors": [format(f, "f") for f in self.factors],
            "product": format(self.product, "f") if self.product is not None else None,
            "state": self.state,
            "raw": self.raw,
        }


def split_two_story_cell(text: str | None) -> tuple[str, str] | None:
    """Split a two-story cell ('top\\nbottom' or 'top / bottom' with two numeric lines)."""
    if text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    for sep in _TWO_STORY_SEPS:
        if sep in raw:
            parts = [p.strip() for p in raw.split(sep) if p.strip()]
            if len(parts) == 2:
                return parts[0], parts[1]
            if len(parts) > 2:
                return parts[0], " ".join(parts[1:])
    if " / " in raw:
        left, right = raw.split(" / ", 1)
        if parse_decimal_exact(left.strip()) is not None and parse_decimal_exact(right.strip()) is not None:
            return left.strip(), right.strip()
    return None


def _scan_leading_number_end(text: str) -> int:
    n = len(text)
    idx = 0
    if idx < n and text[idx] in ("+", "-"):
        idx += 1
    digits_start = idx
    while idx < n and text[idx].isdigit():
        idx += 1
    if idx == digits_start:
        return 0
    while idx < n and text[idx] in _SPACE_CHARS:
        sp = idx
        while sp < n and text[sp] in _SPACE_CHARS:
            sp += 1
        d_end = sp
        while d_end < n and text[d_end].isdigit():
            d_end += 1
        if d_end - sp == 3:
            idx = d_end
        else:
            break
    if idx < n and text[idx] in (",", "."):
        f_end = idx + 1
        while f_end < n and text[f_end].isdigit():
            f_end += 1
        if f_end > idx + 1:
            idx = f_end
    return idx


def split_quantity_and_unit(
    text: str | None,
    canonical_aliases: Mapping[str, Sequence[str]] | None = None,
) -> QuantityUnitSplit:
    """Split a combined quantity + unit cell (e.g. '12,5 100 м²') without regex."""
    if text is None:
        return QuantityUnitSplit(None, None, None, None, Decimal("1"), "", "absent")
    raw = str(text).strip()
    if raw == "":
        return QuantityUnitSplit(None, "", None, None, Decimal("1"), "", "empty")
    num_end = _scan_leading_number_end(raw)
    if num_end == 0:
        u_base, u_mult, canon = normalize_unit(raw, canonical_aliases)
        return QuantityUnitSplit(None, None, raw, u_base, u_mult, canon, "gap")
    qty_raw = raw[:num_end].strip()
    qty_val = parse_decimal_exact(qty_raw)
    if qty_val is None:
        return QuantityUnitSplit(None, qty_raw, None, None, Decimal("1"), "", "gap")
    tail = raw[num_end:].strip()
    if not tail:
        state = "zero" if qty_val == 0 else "present"
        return QuantityUnitSplit(qty_val, qty_raw, None, None, Decimal("1"), "", state)
    u_base, u_mult, canon = normalize_unit(tail, canonical_aliases)
    if not canon:
        canon = canonical_unit_base(tail, canonical_aliases)
    state = "zero" if qty_val == 0 else "present"
    return QuantityUnitSplit(qty_val, qty_raw, tail, u_base, u_mult, canon, state)


def _clean_factor_token(token: str) -> str:
    t = token.strip()
    for prefix in ("К=", "к=", "K=", "k="):
        if t.startswith(prefix):
            t = t[2:].strip()
            break
    if t.endswith(")") and t.startswith("("):
        t = t[1:-1].strip()
    return t


def parse_multiplier(text: str | None) -> ParsedMultiplier:
    """Parse single or compound multiplicative coefficients (e.g. '1,15 × 1,25' or 'К=1.08*0.95')."""
    if text is None:
        return ParsedMultiplier((), None, "absent", None)
    raw = str(text).strip()
    if raw == "":
        return ParsedMultiplier((), None, "empty", raw)
    normalized = raw.replace(";", "*")
    for ch in _MUL_CHARS:
        normalized = normalized.replace(ch, "*")
    parts = [p for p in (_clean_factor_token(tok) for tok in normalized.split("*")) if p]
    if not parts:
        return ParsedMultiplier((), None, "empty", raw)
    factors: list[Decimal] = []
    prod = Decimal("1")
    for part in parts:
        val = parse_decimal_exact(part)
        if val is None or not val.is_finite():
            return ParsedMultiplier((), None, "gap", raw)
        factors.append(val)
        prod *= val
    state = "zero" if prod == 0 else "present"
    return ParsedMultiplier(tuple(factors), prod, state, raw)


splitTwoStoryCell = split_two_story_cell
splitQuantityAndUnit = split_quantity_and_unit
parseMultiplier = parse_multiplier
