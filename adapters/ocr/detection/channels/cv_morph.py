"""Morphological line extraction, clustering, and edge probability helpers for CV/LSD."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from adapters.common.bbox import token_cut_ratio as _token_cut_ratio
from adapters.ocr.contracts.grid import P_VEC_DEFAULT, Segment

try:
    import numpy as _np
except Exception:  # pragma: no cover - pure-Python fallback
    _np = None

CV_SPAN_GAP_FACTOR = 1.8
CV_SPAN_PSI_CUT_MAX = 0.25

__all__ = [
    "CV_SPAN_GAP_FACTOR",
    "CV_SPAN_PSI_CUT_MAX",
    "P_VEC_DEFAULT",
    "Segment",
    "_cluster_coords",
    "_detect_axis_candidates",
    "_extract_runs",
    "_segment_prob_along_axis",
    "_snap_and_join_segments",
    "_token_cut_ratio",
]


def _cluster_coords(values: Sequence[float], tol: float, *, max_count: int | None = None) -> list[float]:
    if not values:
        return []
    ordered = sorted(float(v) for v in values)
    groups: list[list[float]] = [[ordered[0]]]
    for v in ordered[1:]:
        if v - groups[-1][-1] <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    centers = [sum(g) / len(g) for g in groups]
    if max_count is not None and len(centers) > max_count:
        centers = sorted(
            centers,
            key=lambda c: sum(1 for v in ordered if abs(v - c) <= tol),
            reverse=True,
        )[:max_count]
        centers.sort()
    return centers


def _snap_and_join_segments(
    segments: Sequence[Segment],
    *,
    snap_tol: float,
    join_tol: float,
    prob: float,
    source: str,
) -> list[Segment]:
    if not segments:
        return []
    out: list[Segment] = []
    for orient in ("H", "V"):
        grp = [s for s in segments if s.orientation == orient]
        if not grp:
            continue
        axes = _cluster_coords([s.coord for s in grp], snap_tol)
        buckets: dict[int, list[tuple[float, float, float, str, bool]]] = {}
        for s in grp:
            idx = min(range(len(axes)), key=lambda i: abs(axes[i] - s.coord))
            lo, hi = (s.x0, s.x1) if orient == "H" else (s.y0, s.y1)
            if hi > lo:
                buckets.setdefault(idx, []).append((lo, hi, s.thickness, s.kind, s.dashed))
        for idx, items in sorted(buckets.items()):
            pos = axes[idx]
            items.sort(key=lambda t: (t[0], t[1]))
            cur_lo, cur_hi, cur_t, cur_k, cur_d = items[0]
            for lo, hi, thick, kind, dashed in items[1:]:
                if lo - cur_hi <= join_tol:
                    cur_hi = max(cur_hi, hi)
                    cur_t = max(cur_t, thick)
                    cur_d = cur_d or dashed
                else:
                    if orient == "H":
                        out.append(Segment("H", cur_lo, pos, cur_hi, pos, cur_t, cur_k, cur_d, prob, source))
                    else:
                        out.append(Segment("V", pos, cur_lo, pos, cur_hi, cur_t, cur_k, cur_d, prob, source))
                    cur_lo, cur_hi, cur_t, cur_k, cur_d = lo, hi, thick, kind, dashed
            if orient == "H":
                out.append(Segment("H", cur_lo, pos, cur_hi, pos, cur_t, cur_k, cur_d, prob, source))
            else:
                out.append(Segment("V", pos, cur_lo, pos, cur_hi, cur_t, cur_k, cur_d, prob, source))
    return out


def _extract_runs(mask: bytes | bytearray, w: int, h: int, orient: str, *, min_len: int) -> list[Segment]:
    segs: list[Segment] = []
    min_run = max(8, min_len)
    for y in range(h):
        row = y * w
        x = 0
        while x < w:
            if mask[row + x] == 0:
                start = x
                while x < w and mask[row + x] == 0:
                    x += 1
                if x - start >= min_run:
                    if orient == "H":
                        segs.append(
                            Segment("H", float(start), float(y), float(x), float(y), 1.0, "stroke", False, 0.9, "cv")
                        )
                    else:
                        segs.append(
                            Segment("V", float(y), float(start), float(y), float(x), 1.0, "stroke", False, 0.9, "cv")
                        )
            else:
                x += 1
    return segs


def _detect_axis_candidates(
    raw_ink: bytes,
    closed_ink: bytes | bytearray,
    w: int,
    h: int,
    orient: str,
    *,
    min_coverage: float,
    tol: float,
    max_axes: int,
    tokens: Sequence[Any] = (),
) -> list[float]:
    if _np is not None and w > 0 and h > 0:
        raw_counts = (_np.frombuffer(raw_ink, dtype=_np.uint8).reshape(h, w) == 0).sum(axis=1).tolist()
        closed_counts = (_np.frombuffer(closed_ink, dtype=_np.uint8).reshape(h, w) == 0).sum(axis=1).tolist()
    else:
        raw_counts = [raw_ink[y * w : (y + 1) * w].count(0) for y in range(h)]
        closed_counts = [closed_ink[y * w : (y + 1) * w].count(0) for y in range(h)]
    min_px = max(12, int(w * min_coverage))
    raw_hits: list[float] = []
    for y in range(h):
        c_cnt = closed_counts[y]
        if c_cnt < min_px:
            continue
        r_cnt = raw_counts[y]
        if r_cnt < max(6, int(min_px * 0.25)):
            continue
        above = [raw_counts[ny] for ny in (y - 6, y - 5, y - 4) if 0 <= ny < h]
        below = [raw_counts[ny] for ny in (y + 4, y + 5, y + 6) if 0 <= ny < h]
        a_avg = (sum(above) / len(above)) if above else 0.0
        b_avg = (sum(below) / len(below)) if below else 0.0
        is_sharp_rule = r_cnt >= max(6.0, 2.0 * max(a_avg, b_avg))
        is_strong_solid = r_cnt >= 0.65 * w and max(a_avg, b_avg) < 0.70 * r_cnt
        is_tilted_v = False
        if (
            orient == "V"
            and c_cnt >= max(min_px, int(0.25 * w))
            and r_cnt >= 0.95 * c_cnt
            and r_cnt >= 1.50 * max(a_avg, b_avg)
        ):
            c_abv = [closed_counts[ny] for ny in (y - 10, y - 9, y - 8) if 0 <= ny < h]
            c_bel = [closed_counts[ny] for ny in (y + 8, y + 9, y + 10) if 0 <= ny < h]
            c_wide = max(
                (sum(c_abv) / len(c_abv)) if c_abv else 0.0,
                (sum(c_bel) / len(c_bel)) if c_bel else 0.0,
            )
            if c_cnt >= 2.5 * c_wide:
                is_tilted_v = True
        if is_strong_solid or is_sharp_rule or is_tilted_v:
            if (
                orient == "H"
                and tokens
                and (r_cnt / max(1, w)) < 0.45
                and _token_cut_ratio("H", float(y), 0.0, float(w), tokens) > 0.30
            ):
                continue
            raw_hits.append(float(y))
    return _cluster_coords(raw_hits, tol, max_count=max_axes)


def _segment_prob_along_axis(
    raw_ink: bytes,
    closed_ink: bytes | bytearray,
    w: int,
    h: int,
    pos: int,
    lo: int,
    hi: int,
    *,
    orient: str,
    tokens: Sequence[Any],
    h_row: float,
) -> float:
    lo = max(0, lo)
    hi = min(w, hi)
    span = hi - lo
    if span <= 2:
        return 0.0
    y0, y1 = max(0, pos - 2), min(h, pos + 3)
    if _np is not None and y1 > y0:
        r_band = _np.frombuffer(raw_ink, dtype=_np.uint8).reshape(h, w)[y0:y1, lo:hi]
        c_band = _np.frombuffer(closed_ink, dtype=_np.uint8).reshape(h, w)[y0:y1, lo:hi]
        raw_hits = int((r_band == 0).any(axis=0).sum())
        c_col = (c_band == 0).any(axis=0)
        closed_hits = int(c_col.sum())
        if closed_hits == span:
            max_gap = 0
        elif closed_hits == 0:
            max_gap = span
        else:
            hit_pos = _np.flatnonzero(c_col)
            max_gap = int(
                max(int(hit_pos[0]), int(span - 1 - hit_pos[-1]), int((_np.diff(hit_pos) - 1).max(initial=0)))
            )
    else:
        band = range(y0, y1)
        raw_hits = closed_hits = max_gap = cur_gap = 0
        for x in range(lo, hi):
            if any(raw_ink[y * w + x] == 0 for y in band):
                raw_hits += 1
            if any(closed_ink[y * w + x] == 0 for y in band):
                closed_hits += 1
                max_gap = max(max_gap, cur_gap)
                cur_gap = 0
            else:
                cur_gap += 1
        max_gap = max(max_gap, cur_gap)
    raw_ratio = raw_hits / span
    closed_ratio = closed_hits / span
    if raw_ratio >= 0.72:
        return min(0.99, 0.78 + 0.21 * raw_ratio)
    if span >= 12 and _np is not None and y1 > y0:
        pad_end = min(3, span // 5)
        int_band = r_band[:, pad_end : span - pad_end]
        int_raw_ratio = int((int_band == 0).any(axis=0).sum()) / max(1, span - 2 * pad_end)
    elif span >= 12:
        pad_end = min(3, span // 5)
        int_hits = sum(
            1 for x in range(lo + pad_end, hi - pad_end) if any(raw_ink[y * w + x] == 0 for y in range(y0, y1))
        )
        int_raw_ratio = int_hits / max(1, span - 2 * pad_end)
    else:
        int_raw_ratio = raw_ratio
    psi_cut = _token_cut_ratio(orient, float(pos), float(lo), float(hi), tokens)
    if closed_ratio >= 0.65 and int_raw_ratio >= 0.28 and psi_cut < CV_SPAN_PSI_CUT_MAX:
        return min(0.92, 0.58 + 0.34 * closed_ratio)
    if int_raw_ratio >= 0.20 and max_gap <= CV_SPAN_GAP_FACTOR * max(h_row, 8.0) and psi_cut < CV_SPAN_PSI_CUT_MAX:
        return max(0.55, min(0.84, 0.45 + 0.5 * closed_ratio - 0.3 * psi_cut))
    return max(0.0, min(0.5, 0.45 * raw_ratio + 0.25 * closed_ratio - 0.35 * psi_cut))
