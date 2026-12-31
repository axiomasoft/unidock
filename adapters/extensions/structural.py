"""Domain-neutral structural and exact Decimal helpers shared by D12 extensions.

Zero domain keywords, zero Russian regexes, zero assumptions about document types.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from adapters.common.numeric import parse_decimal_flexible
from adapters.extensions.base import DomainBlock


def parse_decimal_exact(text: str) -> Decimal | None:
    """Strict non-regex Decimal parser handling spaces/NBSP thousands and comma/dot decimals."""
    return parse_decimal_flexible(text) if isinstance(text, str) else None


def table_rows(
    table: Mapping[str, Any],
    *,
    include_hidden: bool = False,
) -> list[tuple[int, dict[int, str]]]:
    """Converts flat table cell records into sorted (row_index, {col_index: text}) pairs."""
    by_row: dict[int, dict[int, str]] = {}
    for cell in table.get("cells", ()):
        if not include_hidden and cell.get("visibility") in ("hidden", "ocg_off"):
            continue
        by_row.setdefault(int(cell["row"]), {})[int(cell["col"])] = str(cell.get("text", "")).strip()
    return [(r, by_row[r]) for r in sorted(by_row)]


def column_type_signature(
    table: Mapping[str, Any],
    *,
    skip_rows: Sequence[int] = (),
) -> tuple[str, ...]:
    """Classifies each column purely by cell value distributions: index | numeric | text | empty."""
    ncols = int(table.get("cols", 0))
    if ncols <= 0:
        return ()
    skip = set(skip_rows)
    counts: list[dict[str, int]] = [{"index": 0, "numeric": 0, "text": 0} for _ in range(ncols)]
    for r, row in table_rows(table):
        if r in skip:
            continue
        for c, txt in row.items():
            if not (0 <= c < ncols) or not txt:
                continue
            val = parse_decimal_exact(txt)
            if val is not None and val.is_finite():
                if val == val.to_integral_value() and val > 0 and "." not in txt and "," not in txt:
                    counts[c]["index"] += 1
                else:
                    counts[c]["numeric"] += 1
            else:
                counts[c]["text"] += 1
    sig: list[str] = []
    for bucket in counts:
        total = bucket["index"] + bucket["numeric"] + bucket["text"]
        if total == 0:
            sig.append("empty")
        elif bucket["text"] >= bucket["numeric"] + bucket["index"]:
            sig.append("text")
        elif bucket["numeric"] > 0:
            sig.append("numeric")
        else:
            sig.append("index")
    return tuple(sig)


def signature_similarity(sig_a: Sequence[str], sig_b: Sequence[str]) -> float:
    """Computes column-signature compatibility in [0.0, 1.0] (1.0 requires matching width)."""
    if not sig_a or len(sig_a) != len(sig_b):
        return 0.0
    matches = 0.0
    for a, b in zip(sig_a, sig_b, strict=False):
        if a == b:
            matches += 1.0
        elif {a, b} == {"index", "numeric"} or "empty" in (a, b):
            matches += 0.5
    return matches / len(sig_a)


_PENNY = Decimal("0.01")
_TRIPLE_SAMPLE_K = 25


def _safe_quantize_penny(val: Decimal) -> Decimal | None:
    """Quantize a finite Decimal to 2dp, returning None on OCR-noise overflow."""
    if not val.is_finite():
        return None
    try:
        return val.quantize(_PENNY, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None


def _parse_and_quantize_rows(
    rows: Sequence[tuple[int, Mapping[int, str]]],
    skip_rows: Sequence[int],
) -> tuple[list[dict[int, Decimal]], list[dict[int, Decimal]], list[int]]:
    skip = set(skip_rows)
    raw_rows: list[dict[int, Decimal]] = []
    quant_rows: list[dict[int, Decimal]] = []
    cols: set[int] = set()
    for r, row in rows:
        if r in skip:
            continue
        nums: dict[int, Decimal] = {}
        qnums: dict[int, Decimal] = {}
        for c, txt in row.items():
            val = parse_decimal_exact(txt)
            if val is None:
                continue
            qval = _safe_quantize_penny(val)
            if qval is not None:
                nums[c] = val
                qnums[c] = qval
                cols.add(c)
        if len(nums) >= 3:
            raw_rows.append(nums)
            quant_rows.append(qnums)
    return raw_rows, quant_rows, sorted(cols)


def _score_arithmetic_triple(
    raw_rows: Sequence[Mapping[int, Decimal]],
    quant_rows: Sequence[Mapping[int, Decimal]],
    ca: int,
    cb: int,
    cc: int,
    tolerance: Decimal,
    sample_k: int,
) -> tuple[int, int]:
    checked = 0
    ok = 0
    for idx, (row, qrow) in enumerate(zip(raw_rows, quant_rows, strict=False)):
        if ca not in row or cb not in row or cc not in row:
            continue
        checked += 1
        prod = _safe_quantize_penny(row[ca] * row[cb])
        if prod is not None and abs(prod - qrow[cc]) <= tolerance:
            ok += 1
        if idx + 1 >= sample_k and checked >= 5 and ok == 0:
            return 0, 0
    return ok, checked


def discover_arithmetic_triples(
    rows: Sequence[tuple[int, Mapping[int, str]]],
    *,
    tolerance: Decimal = Decimal("0.01"),
    skip_rows: Sequence[int] = (),
    sample_k: int = _TRIPLE_SAMPLE_K,
) -> list[tuple[int, int, int, float]]:
    """Discovers (factor_col_a, factor_col_b, product_col, consistency_ratio) via exact Decimal math."""
    raw_rows, quant_rows, col_list = _parse_and_quantize_rows(rows, skip_rows)
    if not raw_rows:
        return []
    results: list[tuple[int, int, int, float]] = []
    for i, ca in enumerate(col_list):
        for cb in col_list[i + 1 :]:
            for cc in col_list:
                if cc in (ca, cb):
                    continue
                ok, checked = _score_arithmetic_triple(raw_rows, quant_rows, ca, cb, cc, tolerance, sample_k)
                if checked > 0 and ok > 0:
                    results.append((ca, cb, cc, ok / checked))
    results.sort(key=lambda t: (-t[3], t[2], t[0], t[1]))
    return results


def order_pages_structurally(
    blocks: Sequence[DomainBlock],
) -> tuple[list[tuple[int, int, list[DomainBlock]]], bool]:
    """Groups visible blocks by physical page and sorts using DB `logical_page` metadata."""
    by_page: dict[int, list[DomainBlock]] = {}
    for b in blocks:
        if b.visibility in ("hidden", "ocg_off"):
            continue
        by_page.setdefault(b.page, []).append(b)
    entries: list[tuple[int, int, list[DomainBlock]]] = []
    for phys_page, page_blocks in by_page.items():
        logical = next((b.logical_page for b in page_blocks if b.logical_page is not None), phys_page)
        entries.append((logical, phys_page, page_blocks))
    entries.sort(key=lambda t: (t[0], t[1]))
    reordered = False
    prev_phys = -1
    for _, phys_page, _ in entries:
        if phys_page < prev_phys:
            reordered = True
            break
        prev_phys = phys_page
    return entries, reordered
