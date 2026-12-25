"""OCR table projection policy for estimates (zero regex imports, model.json-driven).

Replaces the legacy `benchmarks/ocr/estimates.py` stand inside the standalone D12 module:
- reads header/section/chapter/tax/subtotal tokens from `extensions/estimates/model.json`;
- provides `extract`, `percent_check`, `com_arithmetic_check`, and `ssr8_arithmetic_check`
  with exact `Decimal` arithmetic (`ROUND_HALF_UP`);
- bridges `adapters.host.projections.tables.Table` into `DomainDocument` preserving `address/1`
  provenance via `tables_to_domain_document`.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from adapters.extensions.base import DomainBlock, DomainDocument, DomainModelArtifact
from adapters.host.projections.tables import decimal

_DEFAULT_MODEL_PATH = Path(__file__).resolve().parents[1] / "model.json"
_ZERO = Decimal("0")
_PENNY = Decimal("0.01")


def _load_ocr_cfg(weights: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
    if weights is not None:
        return weights.get("ocr_projection") or {}
    return DomainModelArtifact.from_json_file(_DEFAULT_MODEL_PATH).weights.get("ocr_projection") or {}


def _is_positive_int_text(text: str, *, allow_trailing_dot: bool = False) -> bool:
    s = text.strip()
    if allow_trailing_dot and s.endswith("."):
        s = s[:-1]
    return bool(s) and s[0] != "0" and s.isascii() and s.isdigit()


def _parse_trailing_percent(text: str) -> Decimal | None:
    s = " ".join((text or "").split())
    if not s.endswith("%"):
        return None
    body = s[:-1].rstrip()
    idx = len(body)
    while idx > 0 and (body[idx - 1].isdigit() or body[idx - 1] == ","):
        idx -= 1
    token = body[idx:]
    if not token or token.count(",") > 1 or not any(ch.isdigit() for ch in token):
        return None
    if token.startswith(",") or token.endswith(","):
        return None
    return decimal(token)


def _match_numbered_heading(text: str, prefixes: Sequence[str]) -> str | None:
    stripped = text.strip()
    low = stripped.casefold()
    for prefix in prefixes:
        p_low = prefix.casefold()
        if not low.startswith(p_low):
            continue
        rest = stripped[len(prefix) :]
        digits_end = 0
        while digits_end < len(rest) and rest[digits_end].isascii() and rest[digits_end].isdigit():
            digits_end += 1
        if digits_end == 0:
            continue
        if digits_end >= len(rest) or rest[digits_end] not in (".", ":"):
            continue
        after_punct = rest[digits_end + 1 :]
        if after_punct.startswith(" ") and after_punct.strip():
            return rest[:digits_end]
    return None


def _is_parenthesized_tax(text: str, prefixes: Sequence[str]) -> bool:
    stripped = text.strip()
    low = stripped.casefold()
    if not stripped.endswith(")"):
        return False
    for prefix in prefixes:
        p_low = prefix.casefold()
        if not low.startswith(p_low):
            continue
        inner = stripped[len(prefix) : -1]
        if inner.endswith("%"):
            digits = inner[:-1]
            if digits and digits.isascii() and digits.isdigit():
                return True
    return False


def _is_com_header(
    by_cell: Mapping[tuple[int, int], Any],
    header_row: int | None,
    columns: int,
    cfg: Mapping[str, Any],
) -> bool:
    if columns != 6 or header_row is None or header_row < 1:
        return False
    hdr = {
        c: " ".join(by_cell[(header_row - 1, c)].text.split()).casefold()
        for c in range(columns)
        if (header_row - 1, c) in by_cell
    }
    if len(hdr) != 6:
        return False
    com_cfg = cfg.get("com_header") or {}
    checks = (
        (0, com_cfg.get("pos", ())),
        (1, com_cfg.get("name", ())),
        (3, com_cfg.get("qty", ())),
        (4, com_cfg.get("price", ())),
        (5, com_cfg.get("total", ())),
    )
    return all(any(tok.casefold() in hdr[col] for tok in toks) for col, toks in checks if toks)


def _extract_com_table(
    result: dict[str, list[tuple[int, Any]]],
    n: int,
    table: Any,
    by_cell: Mapping[tuple[int, int], Any],
    header_row: int,
    cfg: Mapping[str, Any],
) -> None:
    grand_prefixes = tuple(p.casefold() for p in cfg.get("com_grand_prefixes", ()))
    item_idx = 0
    for r in range(header_row + 1, len(table.layout["y"]) - 1):
        row_cells = {c: by_cell[(r, c)] for c in range(6) if (r, c) in by_cell}
        if not row_cells:
            continue
        label = " ".join(row_cells[1].text.split()) if 1 in row_cells else ""
        if 0 not in row_cells and 5 in row_cells and grand_prefixes and label.casefold().startswith(grand_prefixes):
            result["com_grand_label"].append((n, row_cells[1]))
            result["com_grand_total"].append((n, row_cells[5]))
            continue
        if 0 in row_cells and _is_positive_int_text(row_cells[0].text):
            item_idx += 1
            for role, col in (
                ("com_pos", 0),
                ("com_name", 1),
                ("com_unit", 2),
                ("com_qty", 3),
                ("com_price", 4),
                ("com_total", 5),
            ):
                if col in row_cells:
                    result[role + str(item_idx)].append((n, row_cells[col]))


def _is_ssr8_stream(stream: Any, cfg: Mapping[str, Any]) -> bool:
    if stream is None or stream.columns != 8:
        return False
    hdr = stream.above_text.casefold()
    tokens = cfg.get("ssr8_above_tokens", ())
    return any(tok.casefold() in hdr for tok in tokens)


def _extract_ssr8_stream(
    result: dict[str, list[tuple[int, Any]]],
    n: int,
    stream: Any,
    cfg: Mapping[str, Any],
) -> None:
    skip_prefixes = tuple(p.casefold() for p in cfg.get("ssr8_skip_prefixes", ()))
    item_idx = 0
    for _, cells, full in stream.rows:
        if 7 not in cells or decimal(cells[7].text) is None:
            continue
        c2 = " ".join(cells[2].text.split()).casefold() if 2 in cells else ""
        if skip_prefixes and c2.startswith(skip_prefixes):
            continue
        c0_raw = cells[0].text.strip() if 0 in cells else ""
        if (
            _is_positive_int_text(c0_raw, allow_trailing_dot=True)
            and 1 in cells
            and not (skip_prefixes and full.strip().casefold().startswith(skip_prefixes))
        ):
            item_idx += 1
            result[f"ssr8_pos{item_idx}"].append((n, cells[0]))
            result[f"ssr8_total{item_idx}"].append((n, cells[7]))


def ssr8_arithmetic_check(
    tables: Mapping[int, Any],
    profiles: Sequence[str],
    *,
    weights: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify horizontal row sums col3 + col4 + col5 + col6 == col7 across 8-col stream rows."""
    cfg = _load_ocr_cfg(weights)
    checked, consistent, mismatch = 0, 0, 0
    for table in tables.values():
        stream = table.stream_rows(profiles)
        if not _is_ssr8_stream(stream, cfg):
            continue
        for _, cells, _ in stream.rows:
            if 7 not in cells:
                continue
            total = decimal(cells[7].text)
            comps = [decimal(cells[c].text) for c in (3, 4, 5, 6) if c in cells]
            if total is None or not comps or any(v is None for v in comps):
                continue
            checked += 1
            if sum(comps, _ZERO).quantize(_PENNY, rounding=ROUND_HALF_UP) == total:
                consistent += 1
            else:
                mismatch += 1
    if not checked:
        return {"status": "missing", "checked": 0, "consistent": 0, "mismatch": 0}
    status = "consistent" if mismatch == 0 else ("partial" if consistent else "mismatch")
    return {"status": status, "checked": checked, "consistent": consistent, "mismatch": mismatch}


def extract(
    tables: Mapping[int, Any],
    profiles: Sequence[str],
    *,
    weights: Mapping[str, Any] | None = None,
) -> dict[str, tuple[int, Any]]:
    """Domain projection over complete OCR tables without document IDs, boxes, or target strings."""
    cfg = _load_ocr_cfg(weights)
    section_prefixes = tuple(cfg.get("section_prefixes", ()))
    chapter_prefixes = tuple(cfg.get("chapter_prefixes", ()))
    tax_prefixes = tuple(cfg.get("tax_prefixes", ()))
    total_header_tokens = frozenset(t.casefold() for t in cfg.get("total_header_tokens", ()))

    result: dict[str, list[tuple[int, Any]]] = defaultdict(list)
    for n, table in tables.items():
        if not table.layout:
            stream = table.stream_rows(profiles)
            if _is_ssr8_stream(stream, cfg):
                _extract_ssr8_stream(result, n, stream, cfg)
            continue
        by_cell = dict(table.project(profiles))
        header_row = table.layout.get("column_index_row")
        if _is_com_header(by_cell, header_row, table.columns, cfg):
            _extract_com_table(result, n, table, by_cell, header_row, cfg)
            continue
        stream = table.stream_rows(profiles)
        if _is_ssr8_stream(stream, cfg):
            _extract_ssr8_stream(result, n, stream, cfg)
            continue
        lines: set[int] = set()
        total_row: int | None = None
        for (r, c), reading in by_cell.items():
            text = " ".join(reading.text.split())
            span = table.cells[r, c]["value"]["observation"]["columns"]
            if span == [0, table.columns]:
                sec_num = _match_numbered_heading(text, section_prefixes)
                if sec_num is not None:
                    result["section" + sec_num].append((n, reading))
                if _match_numbered_heading(text, chapter_prefixes) is not None:
                    result["chapter"].append((n, reading))
            if _is_parenthesized_tax(text, tax_prefixes):
                result["tax"].append((n, reading))
            if c == table.columns - 1 and text.casefold() in total_header_tokens:
                total_row = r
            if c == 1 and (r, 2) in by_cell:
                lines.add(r)
        if total_row is None:
            continue
        for i, r in enumerate(sorted(r for r in lines if r > total_row), 1):
            for role, col in (("position", 0), ("name", 2), ("amount", table.columns - 1)):
                if (r, col) in by_cell:
                    result[role + str(i)].append((n, by_cell[r, col]))
    return {k: v[0] for k, v in result.items() if len(v) == 1}


def percent_check(selected: Mapping[str, tuple[int, Any]]) -> str:
    """Independent arithmetic consistency of two proposed rows (base * rate% == amount)."""
    if not {"amount1", "name2", "amount2"} <= selected.keys():
        return "missing"
    rate = _parse_trailing_percent(selected["name2"][1].text)
    base, amount = (decimal(selected[k][1].text) for k in ("amount1", "amount2"))
    if rate is None or base is None or amount is None:
        return "unparsed"
    expected = (base * rate / Decimal("100")).quantize(_PENNY, rounding=ROUND_HALF_UP)
    return "consistent" if expected == amount else "mismatch"


def com_arithmetic_check(selected: Mapping[str, tuple[int, Any]]) -> dict[str, Any]:
    """Verify qty * unit_price == total per item and sum(totals) == grand total."""
    indices = sorted(int(k[9:]) for k in selected if k.startswith("com_total"))
    if not indices:
        return {"status": "missing", "rows": {}, "grand": "missing"}
    row_checks: dict[str, str] = {}
    running = _ZERO
    all_totals = True
    for i in indices:
        qty = decimal(selected[f"com_qty{i}"][1].text) if f"com_qty{i}" in selected else None
        price = decimal(selected[f"com_price{i}"][1].text) if f"com_price{i}" in selected else None
        tot = decimal(selected[f"com_total{i}"][1].text) if f"com_total{i}" in selected else None
        if tot is None:
            all_totals = False
            row_checks[str(i)] = "unparsed"
            continue
        running += tot
        if qty is None or price is None:
            row_checks[str(i)] = "unparsed"
        else:
            calc = (qty * price).quantize(_PENNY, rounding=ROUND_HALF_UP)
            row_checks[str(i)] = "consistent" if calc == tot else "mismatch"
    if "com_grand_total" not in selected:
        grand = "missing"
    elif not all_totals:
        grand = "unparsed"
    else:
        gt = decimal(selected["com_grand_total"][1].text)
        grand = "unparsed" if gt is None else ("consistent" if running == gt else "mismatch")
    if grand == "consistent" and all(v == "consistent" for v in row_checks.values()):
        status = "consistent"
    elif grand == "consistent" and any(v == "consistent" for v in row_checks.values()):
        status = "partial"
    else:
        status = "mismatch"
    return {"status": status, "rows": row_checks, "grand": grand}


def tables_to_domain_document(
    doc_id: str,
    tables: Mapping[int, Any],
    profiles: Sequence[str],
    *,
    family_id: str = "unknown",
    cohort: str = "unknown",
) -> DomainDocument:
    """Converts OCR `Table` projections into a `DomainDocument` preserving `address/1`."""
    blocks: list[DomainBlock] = []
    for page_no in sorted(tables):
        table = tables[page_no]
        if table.layout:
            by_cell = dict(table.project(profiles))
            if not by_cell:
                continue
            max_r = max(r for r, _ in by_cell) + 1
            ncols = int(table.columns)
            cells = [
                {"row": r, "col": c, "text": reading.text}
                for (r, c), reading in sorted(by_cell.items())
            ]
            first_reading = next(iter(by_cell.values()))
            blocks.append(
                DomainBlock(
                    block_id=f"ocr-p{page_no}-table",
                    page=page_no,
                    role="table",
                    text="",
                    address=first_reading.address,
                    table={"rows": max_r, "cols": ncols, "cells": cells},
                )
            )
            continue
        stream = table.stream_rows(profiles)
        if stream is None:
            continue
        if stream.above_text.strip():
            first_addr = stream.rows[0][1][min(stream.rows[0][1])].address if stream.rows and stream.rows[0][1] else None
            blocks.append(
                DomainBlock(
                    block_id=f"ocr-p{page_no}-hdr",
                    page=page_no,
                    role="title",
                    text=stream.above_text.strip(),
                    address=first_addr,
                )
            )
        cells = []
        for idx, (_, row_cells, _) in enumerate(stream.rows):
            for c, reading in sorted(row_cells.items()):
                cells.append({"row": idx, "col": c, "text": reading.text})
        first_addr = stream.rows[0][1][min(stream.rows[0][1])].address if stream.rows and stream.rows[0][1] else None
        if cells:
            blocks.append(
                DomainBlock(
                    block_id=f"ocr-p{page_no}-stream",
                    page=page_no,
                    role="table",
                    text="",
                    address=first_addr,
                    table={"rows": len(stream.rows), "cols": stream.columns, "cells": cells},
                )
            )
    return DomainDocument(doc_id=doc_id, blocks=tuple(blocks), family_id=family_id, cohort=cohort)


class EstimateOcrPolicy:
    """Adapter implementing the neutral OCR benchmark policy protocol."""

    def __init__(self, weights: Mapping[str, Any] | None = None) -> None:
        if weights is None:
            self._weights = DomainModelArtifact.from_json_file(_DEFAULT_MODEL_PATH).weights
        else:
            self._weights = dict(weights)

    def extract(self, tables: Mapping[int, Any], profiles: Sequence[str]) -> dict[str, tuple[int, Any]]:
        return extract(tables, profiles, weights=self._weights)

    def check_arithmetic(
        self,
        code: str,
        tables: Mapping[int, Any],
        profiles: Sequence[str],
        selected: Mapping[str, tuple[int, Any]],
    ) -> Any:
        del code
        if any(k.startswith("com_total") for k in selected):
            return com_arithmetic_check(selected)
        if {"amount1", "name2", "amount2"} <= selected.keys():
            return percent_check(selected)
        cfg = _load_ocr_cfg(self._weights)
        if any(_is_ssr8_stream(t.stream_rows(profiles), cfg) for t in tables.values()):
            return ssr8_arithmetic_check(tables, profiles, weights=self._weights)
        return None


def default_ocr_policy() -> EstimateOcrPolicy:
    return EstimateOcrPolicy()
