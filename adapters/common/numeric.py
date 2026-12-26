"""Canonical exact Decimal parsing, 4-state value classification, and plain formatting."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, localcontext
import re

DASH_TOKENS: frozenset[str] = frozenset({"-", "–", "—", "―", "−"})
UNARY_SIGNS: frozenset[str] = frozenset({"+", "-", "−"})

_STRICT_DECIMAL_RE = re.compile(
    r"^[+-]?(?:[0-9]+|[0-9]{1,3}(?: [0-9]{3})+)(?:[.,][0-9]+)?$"
)
_AMBIG_THREE_DIGIT_RE = re.compile(r"^[+-]?[0-9]{1,3}[.,][0-9]{3}$")
_AMBIG_DOT_THREE_DIGIT_RE = re.compile(r"^[+-]?[0-9]{1,3}\.[0-9]{3}$")
_SPACE_TABLE = str.maketrans({"\u00a0": " ", "\u2009": " ", "\u202f": " ", "−": "-", "–": "-"})


def normalize_numeric_whitespace(text: str) -> str:
    """Collapse Unicode spaces and normalize minus/en-dash signs to ASCII '-'."""
    return " ".join(text.strip().translate(_SPACE_TABLE).split())


def _unwrap_parens(text: str) -> tuple[str, bool] | None:
    if text.startswith("(") and text.endswith(")") and len(text) >= 3:
        inner = text[1:-1].strip()
        return inner, True
    return text, False


def _to_finite_decimal(raw: str) -> Decimal | None:
    try:
        val = Decimal(raw)
    except InvalidOperation:
        return None
    return val if val.is_finite() else None


def parse_decimal_strict(
    text: str | None,
    *,
    reject_ambiguous_three_digit: bool = True,
    dot_only_ambiguous: bool = False,
    allow_parens: bool = False,
    max_len: int = 80,
) -> Decimal | None:
    """Parse unambiguous numeric lexemes strictly as finite Decimal (never float)."""
    if text is None or type(text) is not str:
        return None
    stripped = text.strip()
    if not stripped or len(stripped) > max_len or "\n" in stripped or stripped in DASH_TOKENS:
        return None
    neg_paren = False
    if allow_parens:
        stripped, neg_paren = _unwrap_parens(stripped)  # type: ignore[misc]
    norm = normalize_numeric_whitespace(stripped)
    if not _STRICT_DECIMAL_RE.fullmatch(norm):
        return None
    if reject_ambiguous_three_digit:
        amb_re = _AMBIG_DOT_THREE_DIGIT_RE if dot_only_ambiguous else _AMBIG_THREE_DIGIT_RE
        if amb_re.fullmatch(norm):
            return None
    if neg_paren:
        if norm.startswith(("+", "-")):
            return None
        norm = "-" + norm
    return _to_finite_decimal(norm.replace(" ", "").replace(",", "."))


def _normalize_mixed_separators(raw: str, cleaned: str) -> str | None:
    n_comma, n_dot = cleaned.count(","), cleaned.count(".")
    if n_comma > 1 or n_dot > 1:
        return None
    if n_comma == 1 and n_dot == 1:
        return (
            cleaned.replace(".", "").replace(",", ".")
            if cleaned.rfind(",") > cleaned.rfind(".")
            else cleaned.replace(",", "")
        )
    return cleaned.replace(",", ".") if n_comma == 1 else cleaned


def parse_decimal_flexible(
    text: str | int | Decimal | None,
    *,
    reject_single_digit_dot3: bool = False,
) -> Decimal | None:
    """Non-regex exact Decimal parser accepting mixed thousands/decimal separators."""
    if text is None or isinstance(text, bool):
        return None
    if isinstance(text, Decimal):
        return text if text.is_finite() else None
    if isinstance(text, int):
        return Decimal(text)
    if not isinstance(text, str):
        return None
    raw = text.strip().replace("\u00a0", " ").replace("\u202f", " ").replace("−", "-")
    if not raw or len(raw) > 80:
        return None
    cleaned = raw.replace(" ", "")
    negative = cleaned[0] == "-"
    if cleaned[0] in ("+", "-"):
        cleaned = cleaned[1:]
    if not cleaned or not all(ch.isdigit() or ch in (",", ".") for ch in cleaned):
        return None
    had_dot_only = cleaned.count(".") == 1 and cleaned.count(",") == 0 and "." in raw
    norm = _normalize_mixed_separators(raw, cleaned)
    if norm is None or norm.startswith(".") or norm.endswith("."):
        return None
    if reject_single_digit_dot3 and had_dot_only:
        left, right = norm.split(".")
        if len(right) == 3 and len(left) == 1 and left != "0":
            return None
    val = _to_finite_decimal(norm)
    if val is None:
        return None
    return -val if negative and val != 0 else val


def classify_value_state(text: str | None) -> tuple[str, bool, Decimal | None]:
    """Return exact (value_state, is_critical_numeric, decimal_or_none) distinguishing 0/''/absent."""
    s = (text or "").strip()
    if not s:
        return "empty", False, None
    if s in DASH_TOKENS:
        return "absent", False, None
    val = parse_decimal_strict(s, reject_ambiguous_three_digit=False)
    if val is not None:
        return ("zero" if val == Decimal("0") else "present"), True, val
    return "present", False, None


def format_decimal_plain(val: Decimal, *, strip_trailing_zeros: bool = False) -> str:
    """Format finite Decimal without scientific notation."""
    if not val.is_finite():
        return "0"
    if val == 0:
        return "0"
    if strip_trailing_zeros:
        with localcontext() as ctx:
            ctx.prec = 120
            s = format(val.normalize(), "f")
        s = (s.rstrip("0").rstrip(".") or "0") if "." in s else s
        return "0" if s == "-0" else s
    s = format(val, "f")
    return "0" if s == "-0" else s


__all__ = [
    "DASH_TOKENS",
    "UNARY_SIGNS",
    "classify_value_state",
    "format_decimal_plain",
    "normalize_numeric_whitespace",
    "parse_decimal_flexible",
    "parse_decimal_strict",
]
