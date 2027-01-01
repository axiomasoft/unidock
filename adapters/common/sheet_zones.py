"""Neutral spreadsheet zone classifier separating visible data, hidden bands, and print-area outliers.

Pure Python, zero domain lexemes, zero corpus IDs.
Conservation invariant:
  len(visible_cells)
  + sum(band["cell_count"] for band in hidden_bands if band["kind"] == "hidden_noise")
  + hidden_col_cell_count
  + len(hidden_nonzero_cells)
  + len(outside_print_cells)
  == len(input_records)
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

_MAX_XLSX_COLS = 16384


@dataclass(frozen=True)
class SheetZonePolicy:
    """Typed knobs governing spreadsheet hidden-zone and print-area partitioning."""

    collapse_hidden_noise_rows: bool = True
    extract_hidden_nonzero_rows: bool = True
    filter_hidden_columns: bool = True
    split_outside_print_area: bool = True
    outside_print_area_row_gap: int = 20
    outside_print_area_col_gap: int = 5
    ordinal_index_max: int = 100_000


DEFAULT_SHEET_ZONE_POLICY = SheetZonePolicy()


@dataclass(frozen=True)
class SheetCellRecord:
    """One non-empty normalized worksheet cell annotated with raw visibility and numeric flags."""

    row: int
    col: int
    entry: dict[str, Any]
    row_hidden: bool
    col_hidden: bool
    is_numeric: bool
    is_nonzero_numeric: bool
    is_zero: bool
    is_error: bool
    decimal_value: Decimal | None = None


@dataclass(frozen=True)
class SheetZonePartition:
    """Lossless partition of a visible worksheet's cells into semantic presentation zones."""

    visible_cells: list[dict[str, Any]]
    hidden_nonzero_cells: list[dict[str, Any]]
    outside_print_cells: list[dict[str, Any]]
    hidden_bands: list[dict[str, Any]]
    hidden_cols: list[int]
    hidden_col_cell_count: int
    source_rows: int
    source_cols: int
    print_area: str | None


def _col_letters_to_zero_idx(letters: str) -> int:
    val = 0
    for ch in letters:
        val = val * 26 + (ord(ch) - ord("A") + 1)
    return val - 1


def _is_truthy_flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in ("1", "true")


def extract_declared_hidden_cols(records: Sequence[Mapping[str, Any]]) -> set[int]:
    """Collect 0-based hidden column indices declared in worksheet <col> metadata."""
    hidden: set[int] = set()
    for rec in records:
        cols = rec.get("columns")
        if not isinstance(cols, Sequence) or isinstance(cols, (str, bytes)):
            continue
        for item in cols:
            if not isinstance(item, Mapping) or not _is_truthy_flag(item.get("hidden")):
                continue
            try:
                lo = int(item["min"]) - 1
                hi = int(item["max"]) - 1
            except (KeyError, TypeError, ValueError):
                continue
            if 0 <= lo <= hi < _MAX_XLSX_COLS:
                hidden.update(range(lo, hi + 1))
    return hidden


def _strip_sheet_prefix(part: str) -> str | None:
    if "!" not in part:
        return part
    sheet, ref = part.rsplit("!", 1)
    if not sheet or not ref:
        return None
    if sheet.startswith("'"):
        if len(sheet) < 3 or not sheet.endswith("'"):
            return None
        inner = sheet[1:-1]
        idx = 0
        while idx < len(inner):
            if inner[idx] == "'":
                if idx + 1 >= len(inner) or inner[idx + 1] != "'":
                    return None
                idx += 2
                continue
            idx += 1
    elif "'" in sheet or "!" in sheet:
        return None
    return ref


def _parse_cell_ref(ref: str) -> tuple[int, int] | None:
    if not ref:
        return None
    idx = 1 if ref[0] == "$" else 0
    col_start = idx
    while idx < len(ref) and "A" <= ref[idx] <= "Z":
        idx += 1
    col_letters = ref[col_start:idx]
    if not (1 <= len(col_letters) <= 3):
        return None
    if idx < len(ref) and ref[idx] == "$":
        idx += 1
    row_digits = ref[idx:]
    if not (1 <= len(row_digits) <= 7) or row_digits[0] == "0":
        return None
    if not all("0" <= ch <= "9" for ch in row_digits):
        return None
    return int(row_digits) - 1, _col_letters_to_zero_idx(col_letters)


def _parse_a1_range(part: str) -> tuple[int, int, int, int] | None:
    ref_part = _strip_sheet_prefix(part)
    if ref_part is None:
        return None
    endpoints = ref_part.split(":")
    if len(endpoints) == 1:
        start = _parse_cell_ref(endpoints[0])
        return None if start is None else (start[0], start[1], start[0], start[1])
    if len(endpoints) != 2:
        return None
    start = _parse_cell_ref(endpoints[0])
    end = _parse_cell_ref(endpoints[1])
    if start is None or end is None or start[0] > end[0] or start[1] > end[1]:
        return None
    return start[0], start[1], end[0], end[1]


def parse_print_area_bounds(print_area: str | None) -> tuple[int, int, int, int] | None:
    """Parse an Excel Print_Area formula into a 0-based inclusive union box (r0, c0, r1, c1)."""
    if not print_area:
        return None
    text = str(print_area).strip()
    if not text:
        return None
    r0_min: int | None = None
    c0_min = r1_max = c1_max = 0
    for raw_part in _split_print_area_parts(text):
        part = raw_part.strip()
        if not part:
            continue
        parsed = _parse_a1_range(part)
        if parsed is None:
            continue
        r_start, c_start, r_end, c_end = parsed
        if r0_min is None:
            r0_min, c0_min, r1_max, c1_max = r_start, c_start, r_end, c_end
        else:
            r0_min = min(r0_min, r_start)
            c0_min = min(c0_min, c_start)
            r1_max = max(r1_max, r_end)
            c1_max = max(c1_max, c_end)
    return None if r0_min is None else (r0_min, c0_min, r1_max, c1_max)


def _split_print_area_parts(text: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    in_quote = False
    for ch in text:
        if ch == "'":
            in_quote = not in_quote
        elif ch == "," and not in_quote:
            parts.append("".join(cur))
            cur.clear()
            continue
        cur.append(ch)
    parts.append("".join(cur))
    return parts


def _is_pure_ordinal_row(
    vis_col_cells: Sequence[SheetCellRecord],
    nz_cells: Sequence[SheetCellRecord],
    *,
    leftmost_sheet_col: int,
    ordinal_index_max: int,
) -> bool:
    if len(nz_cells) != 1:
        return False
    lone = nz_cells[0]
    min_row_col = min(c.col for c in vis_col_cells)
    if lone.col != min_row_col or lone.col != leftmost_sheet_col:
        return False
    val = lone.decimal_value
    if val is None or val < 1 or val > ordinal_index_max or val != int(val):
        return False
    others = [c for c in vis_col_cells if c.col > lone.col]
    return not others or any(c.is_zero or c.is_error for c in others) or all(not c.is_numeric for c in others)


def _classify_hidden_row(
    row_cells: Sequence[SheetCellRecord],
    hidden_col_set: set[int],
    *,
    leftmost_sheet_col: int,
    policy: SheetZonePolicy,
) -> tuple[str, list[SheetCellRecord], int, int, int]:
    vis_cells = [c for c in row_cells if c.col not in hidden_col_set and not c.col_hidden]
    hid_col_count = len(row_cells) - len(vis_cells)
    error_count = sum(1 for c in row_cells if c.is_error)
    if not vis_cells:
        return "hidden_noise", [], hid_col_count, 0, error_count
    nz_cells = [c for c in vis_cells if c.is_nonzero_numeric]
    if not nz_cells:
        return "hidden_noise", vis_cells, hid_col_count, 0, error_count
    if _is_pure_ordinal_row(
        vis_cells,
        nz_cells,
        leftmost_sheet_col=leftmost_sheet_col,
        ordinal_index_max=policy.ordinal_index_max,
    ):
        return "hidden_noise", vis_cells, hid_col_count, 0, error_count
    return "hidden_nonzero", vis_cells, hid_col_count, len(nz_cells), error_count


def _has_visible_row_between(sorted_vis_rows: Sequence[int], r_prev: int, r_cur: int) -> bool:
    idx = bisect_right(sorted_vis_rows, r_prev)
    return idx < len(sorted_vis_rows) and sorted_vis_rows[idx] < r_cur


def _merge_hidden_band_rows(
    row_summaries: Sequence[dict[str, Any]],
    sorted_vis_rows: Sequence[int],
) -> list[dict[str, Any]]:
    bands: list[dict[str, Any]] = []
    for item in row_summaries:
        r = int(item["row"])
        if (
            bands
            and bands[-1]["kind"] == item["kind"]
            and not _has_visible_row_between(sorted_vis_rows, bands[-1]["row_end"], r)
        ):
            cur = bands[-1]
            cur["row_end"] = r
            cur["row_count"] = cur["row_end"] - cur["row_start"] + 1
            cur["cell_count"] += item["cell_count"]
            cur["nonzero_count"] += item["nonzero_count"]
            cur["error_count"] += item["error_count"]
        else:
            bands.append(
                {
                    "row_start": r,
                    "row_end": r,
                    "row_count": 1,
                    "cell_count": item["cell_count"],
                    "nonzero_count": item["nonzero_count"],
                    "error_count": item["error_count"],
                    "kind": item["kind"],
                }
            )
    return bands


def _split_distant_print_area(
    visible_cells: list[dict[str, Any]],
    bounds: tuple[int, int, int, int],
    policy: SheetZonePolicy,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    r0, c0, r1, c1 = bounds
    r_gap = policy.outside_print_area_row_gap
    c_gap = policy.outside_print_area_col_gap
    inside: list[dict[str, Any]] = []
    outside: list[dict[str, Any]] = []
    for entry in visible_cells:
        r = int(entry["row"])
        c = int(entry["col"])
        is_distant = r > r1 + r_gap or r + r_gap < r0 or c > c1 + c_gap or c + c_gap < c0
        if is_distant:
            outside.append(entry)
        else:
            inside.append(entry)
    if not inside or not outside:
        return visible_cells, []
    return inside, outside


def partition_sheet_cells(
    records: Sequence[SheetCellRecord],
    *,
    print_area: str | None = None,
    declared_hidden_cols: Iterable[int] = (),
    policy: SheetZonePolicy = DEFAULT_SHEET_ZONE_POLICY,
) -> SheetZonePartition:
    """Partition non-empty worksheet cells into visible grid, hidden bands, and print-area outliers."""
    if not records:
        return SheetZonePartition([], [], [], [], [], 0, 0, 0, print_area)

    source_rows = max(rec.row for rec in records) + 1
    source_cols = max(rec.col for rec in records) + 1
    hidden_col_set: set[int] = set()
    if policy.filter_hidden_columns:
        hidden_col_set = {c for c in declared_hidden_cols if 0 <= c < source_cols}
        hidden_col_set.update(rec.col for rec in records if rec.col_hidden)

    rows_by_idx: dict[int, list[SheetCellRecord]] = defaultdict(list)
    for rec in records:
        rows_by_idx[rec.row].append(rec)

    visible_cells: list[dict[str, Any]] = []
    hidden_nonzero_cells: list[dict[str, Any]] = []
    hidden_col_cell_count = 0
    row_summaries: list[dict[str, Any]] = []
    visible_row_indices: list[int] = []
    vis_col_candidates = [rec.col for rec in records if rec.col not in hidden_col_set and not rec.col_hidden]
    leftmost_sheet_col = min(vis_col_candidates) if vis_col_candidates else 0

    for r in sorted(rows_by_idx):
        row_cells = rows_by_idx[r]
        is_hidden_row = all(c.row_hidden for c in row_cells)
        if not is_hidden_row or (not policy.collapse_hidden_noise_rows and not policy.extract_hidden_nonzero_rows):
            visible_row_indices.append(r)
            for rec in row_cells:
                if rec.col in hidden_col_set or rec.col_hidden:
                    hidden_col_cell_count += 1
                else:
                    visible_cells.append(rec.entry)
            continue

        kind, vis_cells, hid_col_cnt, nz_cnt, err_cnt = _classify_hidden_row(
            row_cells,
            hidden_col_set,
            leftmost_sheet_col=leftmost_sheet_col,
            policy=policy,
        )
        if kind == "hidden_noise" and policy.collapse_hidden_noise_rows:
            row_summaries.append(
                {
                    "row": r,
                    "kind": "hidden_noise",
                    "cell_count": len(row_cells),
                    "nonzero_count": 0,
                    "error_count": err_cnt,
                }
            )
        elif kind == "hidden_nonzero" and policy.extract_hidden_nonzero_rows:
            hidden_col_cell_count += hid_col_cnt
            hidden_nonzero_cells.extend(rec.entry for rec in vis_cells)
            row_summaries.append(
                {
                    "row": r,
                    "kind": "hidden_nonzero",
                    "cell_count": len(vis_cells),
                    "nonzero_count": nz_cnt,
                    "error_count": err_cnt,
                }
            )
        else:
            visible_row_indices.append(r)
            hidden_col_cell_count += hid_col_cnt
            visible_cells.extend(rec.entry for rec in vis_cells)

    hidden_bands = _merge_hidden_band_rows(row_summaries, visible_row_indices)
    outside_print_cells: list[dict[str, Any]] = []
    pa_bounds = parse_print_area_bounds(print_area) if policy.split_outside_print_area else None
    if pa_bounds is not None and visible_cells:
        visible_cells, outside_print_cells = _split_distant_print_area(visible_cells, pa_bounds, policy)

    visible_cells.sort(key=lambda item: (item["row"], item["col"]))
    hidden_nonzero_cells.sort(key=lambda item: (item["row"], item["col"]))
    outside_print_cells.sort(key=lambda item: (item["row"], item["col"]))
    return SheetZonePartition(
        visible_cells=visible_cells,
        hidden_nonzero_cells=hidden_nonzero_cells,
        outside_print_cells=outside_print_cells,
        hidden_bands=hidden_bands,
        hidden_cols=sorted(hidden_col_set),
        hidden_col_cell_count=hidden_col_cell_count,
        source_rows=source_rows,
        source_cols=source_cols,
        print_area=str(print_area).strip() if print_area and str(print_area).strip() else None,
    )
