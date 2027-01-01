"""Deterministic completeness verification for native spreadsheet snapshot synthesis."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

_SHEET_FMTS = frozenset({"xlsx", "xlsm", "xlsb", "ods", "xls", "doc"})
_CELL_REF_RE = re.compile(r"^([A-Z]+)([0-9]+)$")
_RANGE_RE = re.compile(r"^([A-Z]+[0-9]+):([A-Z]+[0-9]+)$")


@dataclass(frozen=True)
class NativeCompletenessPolicy:
    """Typed knobs governing native spreadsheet synthesis completeness checks."""

    check_row_bounds: bool = True
    check_cell_counts: bool = True
    require_every_nonempty_sheet: bool = True


DEFAULT_COMPLETENESS_POLICY = NativeCompletenessPolicy()


def _col_to_idx(letters: str) -> int:
    val = 0
    for ch in letters:
        val = val * 26 + (ord(ch) - ord("A") + 1)
    return val - 1


def _parse_cell_ref(ref: str) -> tuple[int, int] | None:
    m = _CELL_REF_RE.fullmatch(ref.strip().upper())
    if not m:
        return None
    col_s, row_s = m.groups()
    return int(row_s) - 1, _col_to_idx(col_s)


def _collect_merge_origins(
    locator: Mapping[str, Any],
    records: Sequence[Mapping[str, Any]],
) -> set[tuple[int, int]]:
    origins: set[tuple[int, int]] = set()
    sources: list[Any] = []
    if isinstance(locator.get("merge_spans"), list):
        sources.extend(locator["merge_spans"])
    for rec in records:
        if isinstance(rec.get("merge_spans"), list):
            sources.extend(rec["merge_spans"])
    for item in sources:
        if isinstance(item, (list, tuple)) and len(item) == 4:
            try:
                top, _bottom, left, _right = (int(v) for v in item)
            except (TypeError, ValueError):
                continue
            if top >= 0 and left >= 0:
                origins.add((top, left))
            continue
        m = _RANGE_RE.fullmatch(str(item).strip().upper())
        if m and (start := _parse_cell_ref(m.group(1))) is not None:
            origins.add(start)
    return origins


def _count_expected_sheet_cells(
    records: Sequence[Mapping[str, Any]],
    merge_origins: set[tuple[int, int]],
) -> tuple[int, int]:
    coords: set[tuple[int, int]] = set()
    max_row = 0
    for rec in records:
        rec_cells = rec.get("cells")
        if not isinstance(rec_cells, dict):
            continue
        rec_strings = rec.get("strings")
        if not isinstance(rec_strings, dict):
            rec_strings = {}
        for ref, cell in rec_cells.items():
            if not isinstance(cell, dict):
                continue
            cell_ref = str(cell.get("cell") or ref)
            rc = _parse_cell_ref(cell_ref)
            if rc is None or rc in coords:
                continue
            cache = cell.get("cache")
            if not isinstance(cache, dict):
                cache = {}
            raw_state = str(cache.get("state") or "absent")
            cell_type = str(cell.get("type") or "")
            raw_lexeme = "" if cache.get("lexeme") is None else str(cache.get("lexeme"))
            lexeme = (
                str(rec_strings[ref])
                if (ref in rec_strings and rec_strings[ref] is not None)
                else (
                    str(rec_strings[cell_ref])
                    if (cell_ref in rec_strings and rec_strings[cell_ref] is not None)
                    else raw_lexeme
                )
            )
            has_formula = isinstance(cell.get("formula"), dict)
            is_meaningful = (
                raw_state in ("error", "gap")
                or cell_type == "e"
                or has_formula
                or rc in merge_origins
                or bool(lexeme.strip())
            )
            if is_meaningful:
                coords.add(rc)
                max_row = max(max_row, rc[0] + 1)
    return max_row, len(coords)


_AUX_SHEET_SUFFIXES = (":hidden_nonzero", ":outside_print_area")


def _index_sheet_accounting(pages: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    """Aggregate exact row/cell accounting per worksheet across main and auxiliary blocks.

    Invariant: only `kind == 'hidden_noise'` bands contribute to `accounted_cells`, because
    `hidden_nonzero` rows are already represented in the `<part>:hidden_nonzero` block.
    """
    stats: dict[str, dict[str, int]] = {}
    for pg in pages:
        for blk in pg.get("blocks") or ():
            tbl = blk.get("table")
            if blk.get("role") != "table" or not isinstance(tbl, Mapping):
                continue
            bid = str(blk.get("block_id") or "")
            if bid.endswith(":table"):
                part_id = bid[: -len(":table")]
                rec = stats.setdefault(part_id, {"rows": 0, "cells": 0})
                bands = tbl.get("hidden_bands")
                if not isinstance(bands, Sequence):
                    bands = ()
                band_max_row = max((int(b.get("row_end", -1)) + 1 for b in bands if isinstance(b, Mapping)), default=0)
                noise_cells = sum(
                    int(b.get("cell_count") or 0)
                    for b in bands
                    if isinstance(b, Mapping) and b.get("kind") == "hidden_noise"
                )
                rec["rows"] = max(rec["rows"], int(tbl.get("source_rows") or tbl.get("rows") or 0), band_max_row)
                rec["cells"] += len(tbl.get("cells") or ()) + noise_cells + int(tbl.get("hidden_col_cell_count") or 0)
            elif any(bid.endswith(sfx) for sfx in _AUX_SHEET_SUFFIXES):
                part_id = bid.rsplit(":", 1)[0]
                rec = stats.setdefault(part_id, {"rows": 0, "cells": 0})
                rec["rows"] = max(rec["rows"], int(tbl.get("rows") or 0))
                rec["cells"] += len(tbl.get("cells") or ())
            elif blk.get("address_ref"):
                part_id = str(blk["address_ref"])
                if part_id not in stats:
                    stats[part_id] = {
                        "rows": int(tbl.get("source_rows") or tbl.get("rows") or 0),
                        "cells": len(tbl.get("cells") or ()),
                    }
    return stats


def audit_native_completeness(
    fmt: str,
    parts: Sequence[Mapping[str, Any]],
    blocks_by_part: Mapping[str, Sequence[Mapping[str, Any]]],
    pages: Sequence[Mapping[str, Any]],
    *,
    prefix: str = "",
    policy: NativeCompletenessPolicy = DEFAULT_COMPLETENESS_POLICY,
) -> list[dict[str, Any]]:
    """Verify every non-empty worksheet part survived synthesis with full rows and cells."""
    if fmt not in _SHEET_FMTS:
        return []
    accounting_by_part = _index_sheet_accounting(pages)
    issues: list[dict[str, Any]] = []

    for pmsg in parts:
        pid = str(pmsg.get("part") or "")
        locator = pmsg.get("locator") or {}
        if not (pid.startswith("sheet") or locator.get("kind") == "worksheet"):
            continue
        recs = blocks_by_part.get(pid) or ()
        merge_origins = _collect_merge_origins(locator, recs)
        expected_rows, expected_cells = _count_expected_sheet_cells(recs, merge_origins)
        if expected_cells == 0:
            continue
        full_pid = f"{prefix}{pid}"
        acct = accounting_by_part.get(full_pid)
        if acct is None:
            if policy.require_every_nonempty_sheet:
                issues.append(
                    {
                        "type": "missing_worksheet",
                        "part": full_pid,
                        "expected_rows": expected_rows,
                        "expected_cells": expected_cells,
                    }
                )
            continue
        actual_rows = acct["rows"]
        actual_cells = acct["cells"]
        row_short = policy.check_row_bounds and actual_rows < expected_rows
        cell_short = policy.check_cell_counts and actual_cells < expected_cells
        if row_short or cell_short:
            issues.append(
                {
                    "type": "sheet_completeness_mismatch",
                    "part": full_pid,
                    "expected_rows": expected_rows,
                    "actual_rows": actual_rows,
                    "expected_cells": expected_cells,
                    "actual_cells": actual_cells,
                }
            )
    return issues


def validate_stream_end(
    result: Mapping[str, Any],
    parts: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """Validate optional terminal End frame against received part count."""
    if "end" not in result:
        return None
    end_msg = result.get("end")
    if isinstance(end_msg, Mapping) and end_msg.get("op") == "End":
        end_count = end_msg.get("count")
        if isinstance(end_count, int) and end_count == len(parts):
            return None
        return {
            "type": "incomplete_reader_stream",
            "expected_parts": end_count,
            "actual_parts": len(parts),
        }
    return {
        "type": "incomplete_reader_stream",
        "expected_parts": None,
        "actual_parts": len(parts),
    }


def collect_dangling_fragment_issues(
    seg_buf: Mapping[str, Any],
    part_for_rec: Mapping[str, str],
    *,
    prefix: str = "",
) -> list[dict[str, Any]]:
    """Report any fragmented >1 MiB records that never received their closing last=true packet."""
    issues: list[dict[str, Any]] = []
    for rec_id in sorted(seg_buf):
        pid = part_for_rec.get(rec_id, "root")
        issues.append(
            {
                "type": "truncated_fragment",
                "part": f"{prefix}{pid}",
                "record": str(rec_id),
            }
        )
    return issues


def append_stream_gap_blocks(
    pages: Sequence[dict[str, Any]],
    stream_issue: Mapping[str, Any] | None,
    discrepancies: Sequence[Mapping[str, Any]],
    *,
    prefix: str = "",
    make_gap_block: Any,
) -> None:
    """Attach explicit unreadable gap blocks when stream End or fragment reassembly failed."""
    if not pages:
        return
    gap_blocks: list[dict[str, Any]] = []
    if stream_issue is not None:
        gap_blocks.append(make_gap_block(f"{prefix}root", "incomplete_reader_stream", 1))
    for idx, disc in enumerate(discrepancies, 2):
        if disc.get("type") == "truncated_fragment":
            gap_blocks.append(make_gap_block(str(disc["part"]), "truncated_fragment", idx))
    if gap_blocks:
        pages[-1]["blocks"].extend(gap_blocks)
