"""Deterministic JSON, validation, and numeric parsing helpers for local packages."""

from decimal import Decimal, InvalidOperation
from fractions import Fraction
import hashlib
import json
import re

NUMERIC = re.compile(r"[+-]?(?:[0-9]{1,32}(?:\.[0-9]{1,32})?|\.[0-9]{1,32})(?:[Ee][+-]?[0-9]{1,2})?")
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?: [0-9]{3})+)(?:[.,][0-9]+)?")
_AMBIGUOUS_DECIMAL = re.compile(r"[+-]?[0-9]{1,3}[.,][0-9]{3}")


def require(condition, reason="check failed"):
    if not condition:
        raise ValueError(reason)


def encode(value, *, ensure_ascii=True):
    return json.dumps(
        value,
        ensure_ascii=ensure_ascii,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


def sha(value):
    return hashlib.sha256(
        value if isinstance(value, bytes) else encode(value)
    ).hexdigest()


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate key")
    return result


def strict(raw):
    require(len(raw) <= 1 << 20, "output limit")
    return json.loads(
        raw, object_pairs_hook=unique, parse_constant=lambda _: require(False, "number")
    )


def parse_decimal(text):
    """Treat 1.234 and 1,234 as ambiguous without an explicit locale."""
    normalized = " ".join(text.strip().split()).replace("−", "-")
    if len(normalized) > 80 or not _DECIMAL.fullmatch(normalized):
        return None
    if _AMBIGUOUS_DECIMAL.fullmatch(normalized):
        return None
    try:
        return Decimal(normalized.replace(" ", "").replace(",", "."))
    except InvalidOperation:
        return None


def parse_numeric(value):
    require(value is not None and NUMERIC.fullmatch(value), "non_numeric")
    return Fraction(value)
