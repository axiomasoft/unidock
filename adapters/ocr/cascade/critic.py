"""Generalized Decimal arithmetic critic for table rows, sums, products and percentages."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Context, Decimal, Inexact, InvalidOperation, ROUND_HALF_UP, localcontext
import re

_STRICT_DECIMAL = re.compile(r"([+−-]?)(?:([0-9]{1,3}(?: [0-9]{3})+)|([0-9]+))([.,][0-9]+)?")


def parse_decimal(text: str | None) -> Decimal | None:
    """Parse unambiguous numeric lexemes (supports spaces/NBSP, comma decimal and Unicode minus)."""
    if text is None or not isinstance(text, str):
        return None
    cleaned = text.strip().replace("\u00a0", " ").replace("\u202f", " ")
    if not cleaned or len(cleaned) > 80 or "\n" in cleaned:
        return None
    match = _STRICT_DECIMAL.fullmatch(cleaned)
    if not match:
        return None
    sign, grouped, plain, frac = match.groups()
    whole = (grouped or plain).replace(" ", "")
    if frac and "." in frac and not grouped and len(frac) == 4 and len(whole) <= 3:
        # Ambiguous 1.021 (could be decimal or thousands separator).
        return None
    raw = sign.replace("−", "-") + whole + (frac.replace(",", ".") if frac else "")
    try:
        return Decimal(raw)
    except InvalidOperation:
        return None


def _matches_quantized(expected: Decimal, actual: Decimal) -> str:
    with localcontext() as ctx:
        ctx.prec = 256
        if expected == actual:
            return "exact"
        try:
            if expected.quantize(actual, rounding=ROUND_HALF_UP) == actual:
                return "rounded"
        except InvalidOperation:
            return "mismatch"
    return "mismatch"


def _exact_ctx():
    return localcontext(Context(prec=256, traps=[Inexact]))


def check_product(qty_text: str, price_text: str, total_text: str) -> str:
    qty, price, total = parse_decimal(qty_text), parse_decimal(price_text), parse_decimal(total_text)
    if qty is None or price is None or total is None:
        return "unparsed"
    try:
        with _exact_ctx():
            expected = qty * price
    except Inexact:
        return "unparsed"
    return _matches_quantized(expected, total)


def check_sum(part_texts: Sequence[str], total_text: str) -> str:
    total = parse_decimal(total_text)
    parts = [parse_decimal(t) for t in part_texts]
    if total is None or not parts or any(p is None for p in parts):
        return "unparsed"
    try:
        with _exact_ctx():
            acc = sum((p for p in parts if p is not None), Decimal(0))
    except Inexact:
        return "unparsed"
    return _matches_quantized(acc, total)


def check_percentage(base_text: str, rate_pct_text: str, amount_text: str) -> str:
    base = parse_decimal(base_text)
    rate = parse_decimal(rate_pct_text.rstrip("%").strip() if isinstance(rate_pct_text, str) else None)
    amount = parse_decimal(amount_text)
    if base is None or rate is None or amount is None:
        return "unparsed"
    try:
        with _exact_ctx():
            expected = base * rate / Decimal(100)
    except Inexact:
        return "unparsed"
    return _matches_quantized(expected, amount)


@dataclass(frozen=True)
class ArithmeticFinding:
    kind: str  # "product" | "horizontal_sum" | "vertical_sum" | "percentage"
    cells: tuple[int, ...]
    status: str  # "exact" | "rounded" | "mismatch" | "unparsed"

    def to_dict(self) -> dict:
        return dict(kind=self.kind, cells=list(self.cells), status=self.status)


@dataclass(frozen=True)
class ArithmeticReport:
    findings: tuple[ArithmeticFinding, ...]
    cell_status: dict[int, str]
    checked: int
    consistent: int
    mismatch: int

    def to_dict(self) -> dict:
        return dict(
            checked=self.checked,
            consistent=self.consistent,
            mismatch=self.mismatch,
            findings=[f.to_dict() for f in self.findings],
            cell_status={str(k): v for k, v in sorted(self.cell_status.items())},
        )


def audit_table_arithmetic(
    cell_texts: Mapping[int, str],
    *,
    products: Sequence[tuple[int, int, int]] = (),
    horizontal_sums: Sequence[tuple[Sequence[int], int]] = (),
    vertical_sums: Sequence[tuple[Sequence[int], int]] = (),
    percentages: Sequence[tuple[int, int, int]] = (),
) -> ArithmeticReport:
    """Run generalized Decimal checks and produce per-cell status map for confidence scoring.

    Any mismatch marks all participating cells as `"mismatch"`, which zeros their confidence
    in `adapters.ocr.cascade.confidence.cell_confidence`.
    """
    findings: list[ArithmeticFinding] = []
    cell_status: dict[int, str] = {}

    def record(kind: str, involved: tuple[int, ...], status: str) -> None:
        findings.append(ArithmeticFinding(kind, involved, status))
        if status not in ("exact", "rounded", "mismatch"):
            return
        for idx in involved:
            prev = cell_status.get(idx)
            if prev == "mismatch":
                continue
            cell_status[idx] = status

    for a, b, c in products:
        record("product", (a, b, c), check_product(cell_texts.get(a, ""), cell_texts.get(b, ""), cell_texts.get(c, "")))

    for parts, total_idx in horizontal_sums:
        part_tuple = tuple(parts)
        record(
            "horizontal_sum",
            (*part_tuple, total_idx),
            check_sum([cell_texts.get(i, "") for i in part_tuple], cell_texts.get(total_idx, "")),
        )

    for parts, total_idx in vertical_sums:
        part_tuple = tuple(parts)
        record(
            "vertical_sum",
            (*part_tuple, total_idx),
            check_sum([cell_texts.get(i, "") for i in part_tuple], cell_texts.get(total_idx, "")),
        )

    for base_idx, rate_idx, amount_idx in percentages:
        record(
            "percentage",
            (base_idx, rate_idx, amount_idx),
            check_percentage(
                cell_texts.get(base_idx, ""),
                cell_texts.get(rate_idx, ""),
                cell_texts.get(amount_idx, ""),
            ),
        )

    checked = sum(1 for f in findings if f.status != "unparsed")
    consistent = sum(1 for f in findings if f.status in ("exact", "rounded"))
    mismatch = sum(1 for f in findings if f.status == "mismatch")
    return ArithmeticReport(tuple(findings), cell_status, checked, consistent, mismatch)
