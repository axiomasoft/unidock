"""Total deterministic unit normalizer for estimates (zero regex imports).

Splits leading positive multipliers from measurement units, handling spaces/NBSP/NNBSP
thousands separators and comma/dot decimal separators:
    "1 000 шт" -> ("шт", Decimal("1000"), "шт")
    "100 м²"   -> ("м²", Decimal("100"), "м2")
    "0,5 т"    -> ("т", Decimal("0.5"), "т")
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal

from adapters.extensions.structural import parse_decimal_exact

_DEFAULT_CANONICAL_ALIASES: Mapping[str, Sequence[str]] = {
    "м": ("m", "п.м", "пм", "пог.м", "погм"),
    "м2": ("m2", "кв.м", "квм"),
    "м3": ("m3", "куб.м", "кубм"),
    "т": ("t", "тонн", "тонна"),
    "кг": ("kg",),
    "шт": ("pcs", "штук", "штука"),
}

_SPACE_CHARS = (" ", "\u00a0", "\u202f", "\t")


def canonical_unit_base(
    unit_base: str | None,
    canonical_aliases: Mapping[str, Sequence[str]] | None = None,
) -> str:
    """Normalizes a base unit name for cross-document matching (VOR/KS-2/LSR)."""
    if unit_base is None:
        return ""
    clean = unit_base.strip().casefold()
    clean = clean.replace("²", "2").replace("³", "3")
    clean = "".join(ch for ch in clean if ch not in _SPACE_CHARS)
    clean = clean.rstrip(".")
    aliases = canonical_aliases if canonical_aliases is not None else _DEFAULT_CANONICAL_ALIASES
    for canonical, variants in aliases.items():
        canon_norm = canonical.strip().casefold()
        if clean == canon_norm:
            return canon_norm
        for variant in variants:
            var_norm = "".join(ch for ch in variant.strip().casefold() if ch not in _SPACE_CHARS).rstrip(".")
            if clean == var_norm:
                return canon_norm
    return clean


def _split_leading_number(text: str) -> tuple[str, str] | None:
    """Character-by-character split of a leading positive number (with thousands spaces) and unit."""
    n = len(text)
    if n == 0 or not text[0].isdigit():
        return None

    idx = 0
    # Consume leading integer digits (and grouped thousands separated by spaces).
    while idx < n and text[idx].isdigit():
        idx += 1

    # Check optional thousands groups: space + exactly 3 digits (not followed by a 4th digit).
    while idx < n and text[idx] in _SPACE_CHARS:
        sp = idx
        while sp < n and text[sp] in _SPACE_CHARS:
            sp += 1
        digits_end = sp
        while digits_end < n and text[digits_end].isdigit():
            digits_end += 1
        group_len = digits_end - sp
        if group_len == 3:
            # Verify the digits are part of the numeric multiplier, checking decimal tail too.
            idx = digits_end
        else:
            break

    # Optional fractional part separated by ',' or '.' followed by digits.
    if idx < n and text[idx] in (",", "."):
        dot = idx
        frac_end = dot + 1
        while frac_end < n and text[frac_end].isdigit():
            frac_end += 1
        if frac_end > dot + 1:
            idx = frac_end

    # Require whitespace or a non-digit/non-separator unit tail.
    if idx >= n:
        return None
    tail = text[idx:]
    stripped_tail = tail.lstrip("".join(_SPACE_CHARS))
    if not stripped_tail:
        return None
    if stripped_tail[0].isdigit() or stripped_tail[0] in (",", "."):
        return None

    return text[:idx], stripped_tail


def normalize_unit(
    unit: str | None,
    canonical_aliases: Mapping[str, Sequence[str]] | None = None,
) -> tuple[str | None, Decimal, str]:
    """Total normalizer returning (unit_base, unit_multiplier, canonical_base)."""
    if unit is None:
        return None, Decimal("1"), ""
    trimmed = unit.strip()
    if not trimmed:
        return unit, Decimal("1"), ""

    split = _split_leading_number(trimmed)
    if split is not None:
        raw_mult, raw_base = split
        parsed = parse_decimal_exact(raw_mult)
        if parsed is not None and parsed > 0:
            return raw_base, parsed, canonical_unit_base(raw_base, canonical_aliases)

    return unit, Decimal("1"), canonical_unit_base(unit, canonical_aliases)
