"""Horizontal wide-table stitching (15-25 columns, `overThenDown` / `downThenOver`).

Uses 1D Y-Affine MSAC-RANSAC (`s_y in [0.85, 1.20], tau = 0.007`), row-height Pearson `r_h`,
column-number progression check, repeated left-anchor deduplication (`similarity >= 0.90`)
preserving all `address/1` entries in `source_addresses[]`, and Semi-Markov NW along Y.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from adapters.ocr.assembly.stitching.column_align import (
    AffineFit1D,
    AlignmentOp,
    fit_affine_1d_msac,
    semi_markov_nw_align,
)
from adapters.ocr.pipeline.headers import text_similarity
from adapters.ocr.pipeline.incremental import GraphLink

DEFAULT_H_SCALE_BOUNDS = (0.85, 1.20)
DEFAULT_H_SHIFT_BOUNDS = (-0.20, 0.20)
DEFAULT_H_TAU = 0.007
DEFAULT_H_MIN_INLIERS = 0.70
DEFAULT_H_MIN_ROW_CORR = 0.75
DEFAULT_ANCHOR_SIM_MIN = 0.90

_METHOD_HORIZONTAL = hashlib.sha256(b"horizontal-y-msac-smnw/1").hexdigest()


@dataclass(frozen=True)
class HorizontalStitchResult:
    status: str  # "stitched" | "horizontal_align_gap" | "blocked_by_missing_page_gap"
    stitched: bool
    gap_reason: str | None
    y_affine: AffineFit1D | None
    row_height_corr: float
    deduped_left_cols: tuple[int, ...]
    merged_col_count: int
    merged_rows: tuple[dict[str, Any], ...]
    y_ops: tuple[AlignmentOp, ...]
    link: GraphLink | None = None


def fit_y_affine_msac(
    left_y: Sequence[float],
    right_y: Sequence[float],
    *,
    s_bounds: tuple[float, float] = DEFAULT_H_SCALE_BOUNDS,
    t_bounds: tuple[float, float] = DEFAULT_H_SHIFT_BOUNDS,
    tau: float = DEFAULT_H_TAU,
) -> AffineFit1D:
    """Fit 1D Y-axis affine transform near horizontal seam using bounded-anchor MSAC-RANSAC."""
    if len(left_y) < 2 or len(right_y) < 2:
        return AffineFit1D(1.0, 0.0, 0.0, 0, max(len(left_y), len(right_y)), 1.0, ())
    if max(max(left_y), max(right_y)) <= 1.35 and min(min(left_y), min(right_y)) >= -0.25:
        ly, ry = [float(v) for v in left_y], [float(v) for v in right_y]
    else:
        origin = float(left_y[0])
        span = max(1.0, float(left_y[-1]) - origin)
        ly = [(float(v) - origin) / span for v in left_y]
        ry = [(float(v) - origin) / span for v in right_y]
    return fit_affine_1d_msac(ly, ry, s_bounds=s_bounds, t_bounds=t_bounds, tau=tau)


def row_height_correlation(left_heights: Sequence[float], right_heights: Sequence[float]) -> float:
    """Pearson correlation `r_h` between paired row heights (1.0 for constant matching-scale rows)."""
    n = min(len(left_heights), len(right_heights))
    if n < 2:
        return 0.0
    xs = [float(left_heights[i]) for i in range(n)]
    ys = [float(right_heights[i]) for i in range(n)]
    mx = sum(xs) / n
    my = sum(ys) / n
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx <= 1e-12 and vy <= 1e-12:
        ratio = my / mx if mx > 1e-9 else 0.0
        return 1.0 if DEFAULT_H_SCALE_BOUNDS[0] <= ratio <= DEFAULT_H_SCALE_BOUNDS[1] else 0.0
    if vx <= 1e-12 or vy <= 1e-12:
        return 0.0
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=False))
    return round(cov / math.sqrt(vx * vy), 6)


def _parse_int_header(text: str) -> int | None:
    s = text.strip().strip("().[]")
    return int(s) if s.isascii() and s.isdigit() and int(s) >= 1 else None


def detect_header_col_progression(
    left_header_nums: Sequence[str],
    right_header_nums: Sequence[str],
) -> tuple[bool, int]:
    """Detect column progression `1..k -> [repeated 1..a,] k+1..M`.

    Returns `(is_continuation, repeated_prefix_len)`.
    """
    lnums = [n for n in (_parse_int_header(x) for x in left_header_nums) if n is not None]
    rnums = [n for n in (_parse_int_header(x) for x in right_header_nums) if n is not None]
    if not lnums or not rnums:
        return False, 0
    last_l = lnums[-1]
    if rnums[0] == last_l + 1:
        return True, 0
    # Check repeated leading anchor columns followed by last_l + 1.
    for prefix_len in range(1, min(len(lnums), len(rnums))):
        if rnums[:prefix_len] == lnums[:prefix_len] and rnums[prefix_len] == last_l + 1:
            return True, prefix_len
    return False, 0


def _collect_addresses(*items: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, Mapping):
            continue
        if isinstance(it.get("source_addresses"), list):
            for addr in it["source_addresses"]:
                if isinstance(addr, dict) and addr not in out:
                    out.append(addr)
        addr = it.get("address")
        if isinstance(addr, dict) and addr not in out:
            out.append(addr)
    return out


def _detect_repeated_left_cols(
    left_rows: Sequence[Mapping[str, Any]],
    right_rows: Sequence[Mapping[str, Any]],
    y_ops: Sequence[AlignmentOp],
    *,
    anchor_sim_threshold: float,
    max_prefix: int = 4,
) -> tuple[int, ...]:
    if not left_rows or not right_rows:
        return ()
    l_ncols = max((len(r.get("cells") or ()) for r in left_rows), default=0)
    r_ncols = max((len(r.get("cells") or ()) for r in right_rows), default=0)
    deduped: list[int] = []
    paired = [op for op in y_ops if op.left_indices and op.right_indices]
    if not paired:
        return ()
    for col in range(min(max_prefix, l_ncols, r_ncols)):
        sims: list[float] = []
        for op in paired:
            lr = left_rows[op.left_indices[0]]
            rr = right_rows[op.right_indices[0]]
            lcells = lr.get("cells") or ()
            rcells = rr.get("cells") or ()
            if col >= len(lcells) or col >= len(rcells):
                continue
            lt = str(lcells[col].get("text", "") if isinstance(lcells[col], Mapping) else lcells[col]).strip()
            rt = str(rcells[col].get("text", "") if isinstance(rcells[col], Mapping) else rcells[col]).strip()
            if lt or rt:
                sims.append(text_similarity(lt, rt))
        if sims and (sum(sims) / len(sims)) >= anchor_sim_threshold:
            deduped.append(col)
        else:
            break
    return tuple(deduped)


def _cell_dict(cell: Any, extra_addrs: Sequence[dict[str, Any]] = ()) -> dict[str, Any]:
    if isinstance(cell, Mapping):
        base = dict(cell)
        addrs = _collect_addresses(cell)
    else:
        base = {"text": str(cell)}
        addrs = []
    for a in extra_addrs:
        if a not in addrs:
            addrs.append(a)
    if addrs:
        base["source_addresses"] = addrs
    return base


def _merge_stitched_rows(
    left_rows: Sequence[Mapping[str, Any]],
    right_rows: Sequence[Mapping[str, Any]],
    y_ops: Sequence[AlignmentOp],
    deduped_cols: tuple[int, ...],
) -> tuple[list[dict[str, Any]], int]:
    dedup_set = set(deduped_cols)
    l_ncols = max((len(r.get("cells") or ()) for r in left_rows), default=0)
    r_ncols = max((len(r.get("cells") or ()) for r in right_rows), default=0)
    r_keep = [c for c in range(r_ncols) if c not in dedup_set]
    merged_rows: list[dict[str, Any]] = []

    for op in y_ops:
        l_addrs = [a for li in op.left_indices if li < len(left_rows) for a in _collect_addresses(left_rows[li])]
        r_addrs = [a for ri in op.right_indices if ri < len(right_rows) for a in _collect_addresses(right_rows[ri])]
        row_addrs = list(l_addrs)
        for a in r_addrs:
            if a not in row_addrs:
                row_addrs.append(a)
        l_cells_src = (
            left_rows[op.left_indices[0]].get("cells") or ()
            if op.left_indices and op.left_indices[0] < len(left_rows)
            else ()
        )
        r_cells_src = (
            right_rows[op.right_indices[0]].get("cells") or ()
            if op.right_indices and op.right_indices[0] < len(right_rows)
            else ()
        )

        merged_cells: list[dict[str, Any]] = []
        for c in range(l_ncols):
            src_cell = l_cells_src[c] if c < len(l_cells_src) else {"text": ""}
            extra = list(l_addrs)
            if c in dedup_set and c < len(r_cells_src):
                extra.extend(_collect_addresses(r_cells_src[c]))
                extra.extend(r_addrs)
            merged_cells.append(_cell_dict(src_cell, extra))
        for c in r_keep:
            src_cell = r_cells_src[c] if c < len(r_cells_src) else {"text": ""}
            merged_cells.append(_cell_dict(src_cell, r_addrs))

        merged_rows.append(
            {
                "row_index": len(merged_rows),
                "op": op.op,
                "inferred_border": op.inferred_border,
                "cells": merged_cells,
                "source_addresses": row_addrs,
            }
        )
    return merged_rows, l_ncols + len(r_keep)


def stitch_horizontal_pair(
    left_page: Mapping[str, Any],
    right_page: Mapping[str, Any],
    *,
    snap: str | None = None,
    blocked_by_gap: bool = False,
    s_bounds: tuple[float, float] = DEFAULT_H_SCALE_BOUNDS,
    tau: float = DEFAULT_H_TAU,
    min_inliers: float = DEFAULT_H_MIN_INLIERS,
    min_row_corr: float = DEFAULT_H_MIN_ROW_CORR,
    anchor_sim_threshold: float = DEFAULT_ANCHOR_SIM_MIN,
) -> HorizontalStitchResult:
    """Horizontally stitch two adjacent wide-table pages (`15-25` columns)."""
    if blocked_by_gap:
        return HorizontalStitchResult(
            "blocked_by_missing_page_gap", False, "missing_page_gap", None, 0.0, (), 0, (), ()
        )
    left_y = [float(v) for v in (left_page.get("y_axes") or ())]
    right_y = [float(v) for v in (right_page.get("y_axes") or ())]
    left_rows = list(left_page.get("rows") or ())
    right_rows = list(right_page.get("rows") or ())
    if len(left_y) < 2 or len(right_y) < 2:
        return HorizontalStitchResult("horizontal_align_gap", False, "horizontal_align_gap", None, 0.0, (), 0, (), ())

    fit = fit_y_affine_msac(left_y, right_y, s_bounds=s_bounds, tau=tau)
    if fit.inlier_ratio < min_inliers:
        return HorizontalStitchResult("horizontal_align_gap", False, "horizontal_align_gap", fit, 0.0, (), 0, (), ())

    if max(max(left_y), max(right_y)) <= 1.35 and min(min(left_y), min(right_y)) >= -0.25:
        ly_n, ry_n = left_y, right_y
    else:
        origin = left_y[0]
        span = max(1.0, left_y[-1] - origin)
        ly_n = [(v - origin) / span for v in left_y]
        ry_n = [(v - origin) / span for v in right_y]

    r_h = row_height_correlation(
        [ly_n[i + 1] - ly_n[i] for i in range(len(ly_n) - 1)],
        [ry_n[j + 1] - ry_n[j] for j in range(len(ry_n) - 1)],
    )
    if r_h < min_row_corr:
        return HorizontalStitchResult("horizontal_align_gap", False, "horizontal_align_gap", fit, r_h, (), 0, (), ())

    ly_mapped = [fit.scale * y + fit.shift for y in ly_n]
    y_ops, _ = semi_markov_nw_align(
        [(ly_mapped[i], ly_mapped[i + 1]) for i in range(len(ly_mapped) - 1)],
        [(ry_n[j], ry_n[j + 1]) for j in range(len(ry_n) - 1)],
    )
    deduped_cols = _detect_repeated_left_cols(left_rows, right_rows, y_ops, anchor_sim_threshold=anchor_sim_threshold)
    l_hnums, r_hnums = left_page.get("header_numbers") or (), right_page.get("header_numbers") or ()
    if l_hnums and r_hnums:
        is_prog, rep_len = detect_header_col_progression(l_hnums, r_hnums)
        if not is_prog:
            return HorizontalStitchResult(
                "horizontal_align_gap", False, "horizontal_align_gap", fit, r_h, (), 0, (), y_ops
            )
        if rep_len > len(deduped_cols):
            deduped_cols = tuple(range(rep_len))

    merged_rows, merged_cols = _merge_stitched_rows(left_rows, right_rows, y_ops, deduped_cols)
    link = None
    src_ref, dst_ref = left_page.get("anchor_ref"), right_page.get("anchor_ref")
    if snap and src_ref and dst_ref:
        link = GraphLink(
            src=snap,
            a=str(src_ref),
            dst=snap,
            b=str(dst_ref),
            relation="continues_horizontal",
            method=_METHOD_HORIZONTAL,
            certainty=round(max(0.0, min(1.0, min(fit.inlier_ratio, r_h))), 6),
        )
    return HorizontalStitchResult(
        status="stitched",
        stitched=True,
        gap_reason=None,
        y_affine=fit,
        row_height_corr=r_h,
        deduped_left_cols=deduped_cols,
        merged_col_count=merged_cols,
        merged_rows=tuple(merged_rows),
        y_ops=y_ops,
        link=link,
    )


def stitch_wide_table_pages(
    pages: Sequence[Mapping[str, Any]],
    *,
    layout_order: str = "auto",
    hard_barriers: frozenset[tuple[int, int]] | Sequence[tuple[int, int]] = (),
    snap: str | None = None,
) -> dict[str, Any]:
    """Assemble multi-page wide tables supporting `overThenDown` and `downThenOver` orderings."""
    barriers = frozenset(hard_barriers)
    if not pages:
        return {"layout_order": layout_order, "bands": [], "links": [], "gaps": []}
    if layout_order == "auto":
        # Infer overThenDown if adjacent pages share matching Y-axes and increasing header col numbers.
        order = "downThenOver"
        if len(pages) >= 2 and pages[0].get("header_numbers") and pages[1].get("header_numbers"):
            prog, _ = detect_header_col_progression(pages[0]["header_numbers"], pages[1]["header_numbers"])
            if prog:
                order = "overThenDown"
    else:
        order = layout_order

    if order == "overThenDown":
        groups: list[list[Mapping[str, Any]]] = [[pages[0]]]
        for pg in pages[1:]:
            prev = groups[-1][-1]
            pno_l = int(prev.get("page_no", 0))
            pno_r = int(pg.get("page_no", 0))
            same_band = (pno_l, pno_r) not in barriers and prev.get("band_id", 0) == pg.get("band_id", 0)
            if same_band:
                groups[-1].append(pg)
            else:
                groups.append([pg])
    else:
        # downThenOver: group by band_id across the document.
        by_band: dict[int, list[Mapping[str, Any]]] = {}
        for pg in pages:
            by_band.setdefault(int(pg.get("band_id", 0)), []).append(pg)
        groups = [by_band[k] for k in sorted(by_band)]

    bands: list[dict[str, Any]] = []
    links: list[GraphLink] = []
    gaps: list[dict[str, Any]] = []
    for grp in groups:
        cur: Mapping[str, Any] = grp[0]
        cur_rows = list(cur.get("rows") or ())
        cur_cols = max((len(r.get("cells") or ()) for r in cur_rows), default=0)
        page_nos = [int(cur.get("page_no", 0))]
        for nxt in grp[1:]:
            pno_l, pno_r = int(cur.get("page_no", 0)), int(nxt.get("page_no", 0))
            res = stitch_horizontal_pair(cur, nxt, snap=snap, blocked_by_gap=((pno_l, pno_r) in barriers))
            if res.stitched:
                cur = {**cur, "rows": list(res.merged_rows), "page_no": pno_r, "anchor_ref": nxt.get("anchor_ref")}
                cur_rows = list(res.merged_rows)
                cur_cols = res.merged_col_count
                page_nos.append(pno_r)
                if res.link is not None:
                    links.append(res.link)
            else:
                gaps.append({"left_page": pno_l, "right_page": pno_r, "reason": res.gap_reason or res.status})
                bands.append({"pages": page_nos, "cols": cur_cols, "rows": cur_rows})
                cur = nxt
                cur_rows = list(nxt.get("rows") or ())
                cur_cols = max((len(r.get("cells") or ()) for r in cur_rows), default=0)
                page_nos = [pno_r]
        bands.append({"pages": page_nos, "cols": cur_cols, "rows": cur_rows})
    return {"layout_order": order, "bands": bands, "links": links, "gaps": gaps}
