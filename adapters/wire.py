"""Deterministic JSON, validation, and numeric parsing helpers for local packages."""

from decimal import Decimal
from fractions import Fraction
import hashlib
import json
import re

from adapters.common.numeric import parse_decimal_strict

NUMERIC = re.compile(r"[+-]?(?:[0-9]{1,32}(?:\.[0-9]{1,32})?|\.[0-9]{1,32})(?:[Ee][+-]?[0-9]{1,2})?")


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
    return parse_decimal_strict(text, reject_ambiguous_three_digit=True, max_len=80)


def parse_numeric(value):
    require(value is not None and NUMERIC.fullmatch(value), "non_numeric")
    return Fraction(value)
