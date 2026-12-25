"""Exact Fraction/Decimal arithmetic, rounding preimages, Policies A/B, and RatInterval."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
from fractions import Fraction
from typing import Any

INT64_SAFE_LIMIT = 10**15
OOV_NLL_DEFAULT = Decimal("9.210")
AUTHOR_DEFECT_PRIOR_DEFAULT = Decimal("12.0")


def default_address(part: str, ref: str, *, page: int = 1, row: int = 0) -> dict[str, Any]:
    """Build a valid address/1 object when caller provides only minimal provenance."""
    return {
        "v": 1,
        "space": "local",
        "rev": "r1",
        "snap": "s1",
        "part": part or "math",
        "ref": ref or "node",
        "selector": {"kind": "math_node", "path": [f"p{max(1, int(page))}", f"r{max(0, int(row))}", ref or "node"]},
    }


def ensure_address(
    addr: Mapping[str, Any] | None,
    *,
    fallback_part: str,
    fallback_ref: str,
    page: int = 1,
    row: int = 0,
) -> dict[str, Any]:
    """Return a validated address/1 dictionary without mutating the input."""
    if isinstance(addr, Mapping) and addr.get("v") == 1 and all(
        k in addr for k in ("space", "rev", "snap", "part", "ref", "selector")
    ):
        return {k: addr[k] for k in ("v", "space", "rev", "snap", "part", "ref", "selector")}
    return default_address(fallback_part, fallback_ref, page=page, row=row)


def parse_exact_fraction(raw: str | int | Decimal | Fraction | None) -> Fraction | None:
    """Parse an exact Fraction without ever passing through binary floating point."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Fraction):
        return raw
    if isinstance(raw, int):
        return Fraction(raw, 1)
    if isinstance(raw, Decimal):
        return Fraction(raw) if raw.is_finite() else None
    if not isinstance(raw, str):
        return None
    s = raw.strip().replace("\u00a0", "").replace("\u202f", "").replace(" ", "").replace("−", "-")
    if not s:
        return None
    if "," in s and "." not in s:
        s = s.replace(",", ".")
    try:
        dec = Decimal(s)
    except InvalidOperation:
        return None
    return Fraction(dec) if dec.is_finite() else None


def parse_exact_decimal(raw: str | int | Decimal | None) -> Decimal | None:
    """Parse an exact finite Decimal."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    if isinstance(raw, int):
        return Decimal(raw)
    if not isinstance(raw, str):
        return None
    s = raw.strip().replace("\u00a0", "").replace("\u202f", "").replace(" ", "").replace("−", "-")
    if not s:
        return None
    if "," in s and "." not in s:
        s = s.replace(",", ".")
    try:
        dec = Decimal(s)
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def format_fraction(val: Fraction, decimals: int = 2) -> str:
    """Format a Fraction as a schema-compliant decimal string (exact when terminating)."""
    scale = 10**max(0, int(decimals))
    scaled = val * scale
    if scaled.denominator == 1:
        num = scaled.numerator
        neg = num < 0
        mag = str(abs(num))
        if decimals == 0:
            return f"-{mag}" if neg and mag != "0" else mag
        if len(mag) <= decimals:
            mag = "0" * (decimals + 1 - len(mag)) + mag
        whole, frac = mag[:-decimals], mag[-decimals:]
        frac_trim = frac.rstrip("0")
        if not frac_trim:
            return f"-{whole}" if neg and whole != "0" else whole
        return f"-{whole}.{frac_trim}" if neg else f"{whole}.{frac_trim}"
    for extra in (max(decimals, 6), max(decimals, 12)):
        ex = val * (10**extra)
        if ex.denominator == 1:
            return format_fraction(val, extra)
    return format_fraction(round_fraction(val, max(decimals, 6), "half_up"), max(decimals, 6))


def format_decimal(val: Decimal) -> str:
    """Format a finite Decimal without scientific notation."""
    if not val.is_finite():
        return "0"
    with localcontext() as ctx:
        ctx.prec = 120
        norm = val.normalize()
    text = format(norm, "f")
    return "0" if text == "-0" else text


def round_fraction(value: Fraction, decimals: int, mode: str = "half_up") -> Fraction:
    """Exact rounding of a Fraction to `decimals` places (`half_up` or `half_even`)."""
    scale = 10**max(0, int(decimals))
    scaled = value * scale
    neg = scaled < 0
    mag = abs(scaled)
    quot, rem = divmod(mag.numerator, mag.denominator)
    two_rem = rem * 2
    if two_rem > mag.denominator:
        up = True
    elif two_rem < mag.denominator:
        up = False
    else:
        up = (mode == "half_up") or (quot % 2 == 1)
    res_mag = quot + (1 if up else 0)
    return Fraction(-res_mag if neg else res_mag, scale)


def half_ulp(decimals: int) -> Fraction:
    return Fraction(1, 2 * (10**max(0, int(decimals))))


def one_ulp(decimals: int) -> Fraction:
    return Fraction(1, 10**max(0, int(decimals)))


def policy_a_tolerance(decimals: int, scale_unit: int = 1) -> Fraction:
    """Policy A: exact 0 at scale=1, else scale_unit / (2 * 10^d) (5.00 at scale=1000, d=2)."""
    if scale_unit <= 1:
        return Fraction(0, 1)
    return scale_unit * half_ulp(decimals)


def policy_b_tolerance(
    term_count: int,
    decimals: int,
    mode: str = "half_up",
    has_negative: bool = False,
    scale_unit: int = 1,
) -> Fraction:
    """Policy B: floor(N/2)*10^-d (non-neg half_up) or ceil(N/2)*10^-d (negative or half_even)."""
    n = max(0, int(term_count))
    mult = (n + 1) // 2 if (has_negative or mode == "half_even") else n // 2
    return mult * one_ulp(decimals) + policy_a_tolerance(decimals, scale_unit)


def decimal_rounding_mode(mode: str):
    return ROUND_HALF_EVEN if mode == "half_even" else ROUND_HALF_UP


def exceeds_int64_safe_limit(val: Fraction, decimals: int) -> bool:
    return abs(val) * (10**max(0, int(decimals))) > INT64_SAFE_LIMIT


@dataclass(frozen=True)
class RatInterval:
    """Exact rational interval supporting open and closed endpoints."""

    lo: Fraction | None
    hi: Fraction | None
    lo_inc: bool = True
    hi_inc: bool = True

    @classmethod
    def point(cls, val: Fraction) -> "RatInterval":
        return cls(val, val, True, True)

    @classmethod
    def unbounded(cls) -> "RatInterval":
        return cls(None, None, False, False)

    @classmethod
    def empty(cls) -> "RatInterval":
        return cls(Fraction(1), Fraction(0), True, True)

    def is_empty(self) -> bool:
        if self.lo is None or self.hi is None:
            return False
        return self.lo > self.hi or (self.lo == self.hi and not (self.lo_inc and self.hi_inc))

    def as_point(self) -> Fraction | None:
        if self.lo is not None and self.hi is not None and self.lo_inc and self.hi_inc and self.lo == self.hi:
            return self.lo
        return None

    def contains(self, val: Fraction) -> bool:
        if self.lo is not None and (val < self.lo or (val == self.lo and not self.lo_inc)):
            return False
        if self.hi is not None and (val > self.hi or (val == self.hi and not self.hi_inc)):
            return False
        return True

    def contains_zero(self) -> bool:
        return self.contains(Fraction(0))

    def intersect(self, other: "RatInterval") -> "RatInterval":
        if self.is_empty() or other.is_empty():
            return RatInterval.empty()
        if self.lo is None:
            lo, lo_inc = other.lo, other.lo_inc
        elif other.lo is None:
            lo, lo_inc = self.lo, self.lo_inc
        elif self.lo > other.lo:
            lo, lo_inc = self.lo, self.lo_inc
        elif other.lo > self.lo:
            lo, lo_inc = other.lo, other.lo_inc
        else:
            lo, lo_inc = self.lo, self.lo_inc and other.lo_inc
        if self.hi is None:
            hi, hi_inc = other.hi, other.hi_inc
        elif other.hi is None:
            hi, hi_inc = self.hi, self.hi_inc
        elif self.hi < other.hi:
            hi, hi_inc = self.hi, self.hi_inc
        elif other.hi < self.hi:
            hi, hi_inc = other.hi, other.hi_inc
        else:
            hi, hi_inc = self.hi, self.hi_inc and other.hi_inc
        return RatInterval(lo, hi, lo_inc, hi_inc)

    def neg(self) -> "RatInterval":
        return RatInterval(
            -self.hi if self.hi is not None else None,
            -self.lo if self.lo is not None else None,
            self.hi_inc,
            self.lo_inc,
        )

    def add(self, other: "RatInterval") -> "RatInterval":
        if self.is_empty() or other.is_empty():
            return RatInterval.empty()
        lo = (self.lo + other.lo) if (self.lo is not None and other.lo is not None) else None
        hi = (self.hi + other.hi) if (self.hi is not None and other.hi is not None) else None
        return RatInterval(
            lo,
            hi,
            self.lo_inc and other.lo_inc if lo is not None else False,
            self.hi_inc and other.hi_inc if hi is not None else False,
        )

    def sub(self, other: "RatInterval") -> "RatInterval":
        return self.add(other.neg())

    def mul(self, other: "RatInterval") -> "RatInterval":
        if self.is_empty() or other.is_empty():
            return RatInterval.empty()
        if self.as_point() == 0 or other.as_point() == 0:
            return RatInterval.point(Fraction(0))
        if None in (self.lo, self.hi, other.lo, other.hi):
            return RatInterval.unbounded()
        assert self.lo is not None and self.hi is not None and other.lo is not None and other.hi is not None
        corners = (
            (self.lo * other.lo, self.lo_inc and other.lo_inc),
            (self.lo * other.hi, self.lo_inc and other.hi_inc),
            (self.hi * other.lo, self.hi_inc and other.lo_inc),
            (self.hi * other.hi, self.hi_inc and other.hi_inc),
        )
        lo, lo_inc = corners[0]
        hi, hi_inc = corners[0]
        for val, inc in corners[1:]:
            if val < lo:
                lo, lo_inc = val, inc
            elif val == lo:
                lo_inc = lo_inc or inc
            if val > hi:
                hi, hi_inc = val, inc
            elif val == hi:
                hi_inc = hi_inc or inc
        return RatInterval(lo, hi, lo_inc, hi_inc)

    def scale(self, k: Fraction) -> "RatInterval":
        if self.is_empty():
            return RatInterval.empty()
        if k == 0:
            return RatInterval.point(Fraction(0))
        if k > 0:
            return RatInterval(
                self.lo * k if self.lo is not None else None,
                self.hi * k if self.hi is not None else None,
                self.lo_inc,
                self.hi_inc,
            )
        return RatInterval(
            self.hi * k if self.hi is not None else None,
            self.lo * k if self.lo is not None else None,
            self.hi_inc,
            self.lo_inc,
        )

    def expand(self, tol: Fraction) -> "RatInterval":
        if self.is_empty():
            return RatInterval.empty()
        return RatInterval(
            self.lo - tol if self.lo is not None else None,
            self.hi + tol if self.hi is not None else None,
            self.lo_inc,
            self.hi_inc,
        )


def preimage_interval(target: Fraction, decimals: int, mode: str = "half_up") -> RatInterval:
    """Exact preimage interval {x in Q : round(x, decimals, mode) == target}."""
    h = half_ulp(decimals)
    lo, hi = target - h, target + h
    if mode == "half_even":
        scaled = target * (10**max(0, int(decimals)))
        is_even = scaled.denominator == 1 and (scaled.numerator % 2 == 0)
        return RatInterval(lo, hi, is_even, is_even)
    if target == 0:
        return RatInterval(lo, hi, False, False)
    return RatInterval(lo, hi, True, False)
