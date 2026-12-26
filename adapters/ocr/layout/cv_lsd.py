"""Channels A & B: normalized vector segments, RGB stamp-free CV/LSD lines, and 14 edge features."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageFilter

from adapters.ocr.geometry.color import nick_binarize_lines_only, run_branch_a, run_branch_b

CHANNEL_A_MAX_SEGMENTS = 50_000
CHANNEL_A_SNAP_PT = 1.5
CHANNEL_A_JOIN_PT = 2.5
CHANNEL_A_MAX_THICKNESS_PT = 3.5
CHANNEL_A_MIN_ASPECT = 4.0
CHANNEL_A_MIN_OPACITY = 0.1
P_VEC_DEFAULT = 0.98
CV_MAX_COLS = 128
CV_MAX_ROWS = 512
CV_CLUSTER_TOL_PX = 3.5
CV_SPAN_GAP_FACTOR = 1.8
CV_SPAN_PSI_CUT_MAX = 0.25

EDGE_FEATURE_NAMES: tuple[str, ...] = (
    "p_vec",
    "vec_observed",
    "p_cv",
    "p_tsr",
    "p_ws",
    "ink_density",
    "continuity_ratio",
    "dashed_flag",
    "token_cut_ratio",
    "gap_ratio",
    "neighbor_support",
    "border_align",
    "norm_length",
    "channel_agreement",
)


@dataclass(frozen=True)
class Segment:
    orientation: str  # "H" | "V"
    x0: float
    y0: float
    x1: float
    y1: float
    thickness: float = 1.0
    kind: str = "stroke"
    dashed: bool = False
    prob: float = P_VEC_DEFAULT
    source: str = "vec"

    @property
    def length(self) -> float:
        return (self.x1 - self.x0) if self.orientation == "H" else (self.y1 - self.y0)

    @property
    def coord(self) -> float:
        return 0.5 * (self.y0 + self.y1) if self.orientation == "H" else 0.5 * (self.x0 + self.x1)


@dataclass(frozen=True)
class ChannelAResult:
    status: str  # "ok" | "unobserved"
    segments: tuple[Segment, ...]
    x_axes_px: tuple[float, ...]
    y_axes_px: tuple[float, ...]
    raw_count: int


@dataclass(frozen=True)
class CvGridEvidence:
    x_axes: tuple[float, ...]
    y_axes: tuple[float, ...]
    h_probs: tuple[tuple[float, ...], ...]
    v_probs: tuple[tuple[float, ...], ...]
    segments: tuple[Segment, ...]
    branch_a_summary: dict[str, Any]
    branch_b_summary: dict[str, Any]
    lines_bin: Image.Image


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
        centers = sorted(centers, key=lambda c: sum(1 for v in ordered if abs(v - c) <= tol), reverse=True)[:max_count]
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


def _map_pt(x_pt: float, y_pt: float, pdf_to_px: Callable[[float, float], tuple[float, float]] | None, dpi: int, crop_box: Sequence[float] | None) -> tuple[float, float]:
    if pdf_to_px is not None:
        return pdf_to_px(x_pt, y_pt)
    scale = dpi / 72.0
    if crop_box is not None and len(crop_box) == 4:
        x0, y0, _x1, y1 = (float(v) for v in crop_box)
        return (x_pt - x0) * scale, (y1 - y0 - (y_pt - y0)) * scale
    return x_pt * scale, y_pt * scale


def normalize_channel_a_segments(
    operators: dict[str, Any] | None,
    *,
    pdf_to_px: Callable[[float, float], tuple[float, float]] | None = None,
    dpi: int = 300,
    crop_box: Sequence[float] | None = None,
    snap_pt: float = CHANNEL_A_SNAP_PT,
    join_pt: float = CHANNEL_A_JOIN_PT,
    max_segments: int = CHANNEL_A_MAX_SEGMENTS,
) -> ChannelAResult:
    """Normalize Rust Gatekeeper Channel A vector segments into pixel space with fail-closed overflow."""
    if not isinstance(operators, dict):
        return ChannelAResult("unobserved", (), (), (), 0)
    status = operators.get("channel_a_status")
    raw_list = operators.get("channel_a_segments")
    if status != "ok" or not isinstance(raw_list, list):
        return ChannelAResult("unobserved", (), (), (), len(raw_list) if isinstance(raw_list, list) else 0)
    if len(raw_list) > max_segments:
        return ChannelAResult("unobserved", (), (), (), len(raw_list))
    if not raw_list:
        return ChannelAResult("unobserved", (), (), (), 0)

    filtered_pt: list[Segment] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        orient = str(item.get("o") or item.get("orientation") or "").upper()
        if orient not in ("H", "V"):
            continue
        opacity = float(item.get("alpha", item.get("opacity", 1.0)))
        if opacity <= CHANNEL_A_MIN_OPACITY:
            continue
        x0 = float(item.get("x0", 0.0)) / 1000.0
        y0 = float(item.get("y0", 0.0)) / 1000.0
        x1 = float(item.get("x1", 0.0)) / 1000.0
        y1 = float(item.get("y1", 0.0)) / 1000.0
        if x1 < x0:
            x0, x1 = x1, x0
        if y1 < y0:
            y0, y1 = y1, y0
        thick_pt = float(item.get("t", item.get("thickness", 1000.0))) / 1000.0
        kind = str(item.get("k") or item.get("kind") or "stroke")
        dashed = bool(item.get("d", item.get("dashed", False)))
        length_pt = (x1 - x0) if orient == "H" else (y1 - y0)
        eff_thick = max(thick_pt, (y1 - y0) if orient == "H" else (x1 - x0))
        if length_pt < 4.0:
            continue
        if kind == "fill" and (eff_thick > CHANNEL_A_MAX_THICKNESS_PT or (length_pt / max(eff_thick, 1e-6)) < CHANNEL_A_MIN_ASPECT):
            continue
        filtered_pt.append(Segment(orient, x0, y0, x1, y1, max(eff_thick, 0.25), kind, dashed, P_VEC_DEFAULT, "vec"))

    joined_pt = _snap_and_join_segments(
        filtered_pt,
        snap_tol=snap_pt,
        join_tol=join_pt,
        prob=P_VEC_DEFAULT,
        source="vec",
    )
    if not joined_pt:
        return ChannelAResult("unobserved", (), (), (), len(raw_list))

    px_segs: list[Segment] = []
    scale = dpi / 72.0
    for s in joined_pt:
        p0 = _map_pt(s.x0, s.y0, pdf_to_px, dpi, crop_box)
        p1 = _map_pt(s.x1, s.y1, pdf_to_px, dpi, crop_box)
        if s.orientation == "H":
            px_y = 0.5 * (p0[1] + p1[1])
            px_segs.append(Segment("H", min(p0[0], p1[0]), px_y, max(p0[0], p1[0]), px_y, s.thickness * scale, s.kind, s.dashed, P_VEC_DEFAULT, "vec"))
        else:
            px_x = 0.5 * (p0[0] + p1[0])
            px_segs.append(Segment("V", px_x, min(p0[1], p1[1]), px_x, max(p0[1], p1[1]), s.thickness * scale, s.kind, s.dashed, P_VEC_DEFAULT, "vec"))

    xs = tuple(_cluster_coords([s.coord for s in px_segs if s.orientation == "V"], snap_pt * scale, max_count=CV_MAX_COLS))
    ys = tuple(_cluster_coords([s.coord for s in px_segs if s.orientation == "H"], snap_pt * scale, max_count=CV_MAX_ROWS))
    return ChannelAResult("ok", tuple(px_segs), xs, ys, len(raw_list))


def _morph_close_1d_horizontal(binary: bytes, w: int, h: int, k: int = 15) -> bytearray:
    """Fast 1xK morphological closing on ink (0 = ink, 255 = paper) to bridge dashed strokes."""
    half = k // 2
    dil = bytearray([255] * (w * h))
    for y in range(h):
        row = y * w
        last_ink = -k - 1
        for x in range(w):
            if binary[row + x] == 0:
                last_ink = x
            if x - last_ink <= half:
                dil[row + x] = 0
        last_ink = w + k + 1
        for x in range(w - 1, -1, -1):
            if binary[row + x] == 0:
                last_ink = x
            if last_ink - x <= half:
                dil[row + x] = 0
    out = bytearray([255] * (w * h))
    for y in range(h):
        row = y * w
        run = 0
        for x in range(w):
            run = run + 1 if dil[row + x] == 0 else 0
            if run >= k:
                out[row + x - half] = 0
    return out


def _morph_open_1d_horizontal(binary: bytes | bytearray, w: int, h: int, k_open: int) -> bytearray:
    """Keep only horizontal ink runs (0 = ink) of length >= k_open; erases text glyphs."""
    out = bytearray([255] * (w * h))
    k = max(2, int(k_open))
    for y in range(h):
        row = y * w
        x = 0
        while x < w:
            if binary[row + x] == 0:
                start = x
                while x < w and binary[row + x] == 0:
                    x += 1
                if x - start >= k:
                    out[row + start : row + x] = b"\x00" * (x - start)
            else:
                x += 1
    return out


def _transpose_bytes(data: bytes | bytearray, w: int, h: int) -> bytes:
    out = bytearray(w * h)
    for y in range(h):
        row = y * w
        for x in range(w):
            out[x * h + y] = data[row + x]
    return bytes(out)


def _token_cut_ratio(orient: str, pos: float, lo: float, hi: float, tokens: Sequence[Any]) -> float:
    span = max(1.0, hi - lo)
    cut_len = 0.0
    for tok in tokens:
        box = tok.box if hasattr(tok, "box") else tok[1]
        x0, y0, x1, y1 = (float(v) for v in box)
        if orient == "H":
            if y0 + 0.15 * (y1 - y0) <= pos <= y1 - 0.15 * (y1 - y0):
                ov = min(x1, hi) - max(x0, lo)
                if ov > 0:
                    cut_len += ov
        else:
            if x0 + 0.15 * (x1 - x0) <= pos <= x1 - 0.15 * (x1 - x0):
                ov = min(y1, hi) - max(y0, lo)
                if ov > 0:
                    cut_len += ov
    return min(1.0, cut_len / span)


def _extract_runs(mask: bytes | bytearray, w: int, h: int, orient: str, *, min_len: int) -> list[Segment]:
    # Detect contiguous dark-ink runs along orthogonal scanlines (LSD-style aligned stroke extraction).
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
                        segs.append(Segment("H", float(start), float(y), float(x), float(y), 1.0, "stroke", False, 0.9, "cv"))
                    else:
                        segs.append(Segment("V", float(y), float(start), float(y), float(x), 1.0, "stroke", False, 0.9, "cv"))
            else:
                x += 1
    return segs


def _detect_axis_candidates(raw_ink: bytes, closed_ink: bytes | bytearray, w: int, h: int, orient: str, *, min_coverage: float, tol: float, max_axes: int) -> list[float]:
    del orient
    raw_counts = [raw_ink[y * w : (y + 1) * w].count(0) for y in range(h)]
    min_px = max(12, int(w * min_coverage))
    raw_hits: list[float] = []
    # A true ruled line (solid or dashed) is sharp relative to BOTH sides; text bands fail at edges & core.
    for y in range(h):
        c_cnt = closed_ink[y * w : (y + 1) * w].count(0)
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
        if is_strong_solid or is_sharp_rule:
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
    band = range(max(0, pos - 2), min(h, pos + 3))
    raw_hits = 0
    closed_hits = 0
    max_gap = 0
    cur_gap = 0
    for x in range(lo, hi):
        r_hit = any(raw_ink[y * w + x] == 0 for y in band)
        c_hit = any(closed_ink[y * w + x] == 0 for y in band)
        if r_hit:
            raw_hits += 1
        if c_hit:
            closed_hits += 1
            if cur_gap > max_gap:
                max_gap = cur_gap
            cur_gap = 0
        else:
            cur_gap += 1
    if cur_gap > max_gap:
        max_gap = cur_gap
    raw_ratio = raw_hits / span
    closed_ratio = closed_hits / span
    if raw_ratio >= 0.72:
        return min(0.99, 0.78 + 0.21 * raw_ratio)
    if closed_ratio >= 0.65:
        return min(0.92, 0.58 + 0.34 * closed_ratio)
    # 1D spanning-tree gap bridging for broken borders if gap <= 1.8 * h_row and psi_cut < 0.25.
    psi_cut = _token_cut_ratio(orient, float(pos), float(lo), float(hi), tokens)
    if raw_ratio >= 0.20 and max_gap <= CV_SPAN_GAP_FACTOR * max(h_row, 8.0) and psi_cut < CV_SPAN_PSI_CUT_MAX:
        return max(0.55, min(0.84, 0.45 + 0.5 * closed_ratio - 0.3 * psi_cut))
    return max(0.0, min(0.5, 0.45 * raw_ratio + 0.25 * closed_ratio - 0.35 * psi_cut))


def extract_cv_lines(
    image: Image.Image,
    *,
    tokens: Sequence[Any] = (),
    dpi: int = 300,
    max_cols: int = CV_MAX_COLS,
    max_rows: int = CV_MAX_ROWS,
    cluster_tol_px: float = CV_CLUSTER_TOL_PX,
) -> CvGridEvidence:
    """Extract stamp-suppressed CV/LSD table rules via 1D morphological opening."""
    del dpi
    orig_w, orig_h = image.size
    if image.mode != "L":
        ba = run_branch_a(image)
        bb = run_branch_b(image, ba)
        gray = bb.ocr_gray
        ba_summary, bb_summary = ba.to_summary_dict(), bb.to_summary_dict()
    else:
        gray = image
        ba_summary = {"chromatic_mask_ratio": 0.0, "seal_detector_triggered": False, "seals_count": 0}
        bb_summary = {"stamp_suppressed": False, "nmf_applied": False, "bg_normalized": False, "nick_lines_only": True}
    max_work_dim = 1800
    if max(orig_w, orig_h) > max_work_dim:
        sc = max_work_dim / float(max(orig_w, orig_h))
        work_size = (max(16, int(round(orig_w * sc))), max(16, int(round(orig_h * sc))))
        work_gray = gray.filter(ImageFilter.MinFilter(3)).resize(work_size, Image.Resampling.BOX)
    else:
        work_gray = gray
    lines_bin = nick_binarize_lines_only(work_gray, window=15, k=-0.15)
    w, h = lines_bin.size
    sx, sy = orig_w / float(max(1, w)), orig_h / float(max(1, h))
    scaled_tokens = [
        (t[0] if not hasattr(t, "box") else t.token_id, ((t.box if hasattr(t, "box") else t[1])[0] / sx, (t.box if hasattr(t, "box") else t[1])[1] / sy, (t.box if hasattr(t, "box") else t[1])[2] / sx, (t.box if hasattr(t, "box") else t[1])[3] / sy), t.text if hasattr(t, "text") else t[2])
        for t in tokens
    ]
    raw_buf = bytearray(lines_bin.tobytes())
    # Suppress <1.8% outer scanner margin shadows and creases on full-page renders.
    if min(orig_w, orig_h) >= 600:
        mx, my = max(4, int(w * 0.018)), max(4, int(h * 0.018))
        for y in range(my):
            raw_buf[y * w : (y + 1) * w] = b"\xff" * w
            raw_buf[(h - 1 - y) * w : (h - y) * w] = b"\xff" * w
        for y in range(my, h - my):
            row = y * w
            raw_buf[row : row + mx] = b"\xff" * mx
            raw_buf[row + w - mx : row + w] = b"\xff" * mx
    h_raw = bytes(raw_buf)
    v_raw = _transpose_bytes(h_raw, w, h)
    # Bridge dashed/dotted strokes (k=11), open to keep line-like runs, then filter sharp peaks.
    k_open_h = max(24, int(w * 0.04)) if min(w, h) >= 300 else max(12, int(w * 0.12))
    k_open_v = max(18, int(h * 0.022)) if min(w, h) >= 300 else max(12, int(h * 0.12))
    h_closed = _morph_open_1d_horizontal(_morph_close_1d_horizontal(h_raw, w, h, k=11), w, h, k_open_h)
    v_closed = _morph_open_1d_horizontal(_morph_close_1d_horizontal(v_raw, h, w, k=11), h, w, k_open_v)
    eff_tol = max(cluster_tol_px, max(w, h) * 0.003)
    y_work = _detect_axis_candidates(h_raw, h_closed, w, h, "H", min_coverage=0.14, tol=eff_tol, max_axes=max_rows)
    x_work = _detect_axis_candidates(v_raw, v_closed, h, w, "V", min_coverage=0.04, tol=eff_tol, max_axes=max_cols)
    diffs_y = sorted(b - a for a, b in zip(y_work, y_work[1:]) if b > a)
    h_row = diffs_y[len(diffs_y) // 2] if diffs_y else 20.0
    h_probs = tuple(tuple(round(_segment_prob_along_axis(h_raw, h_closed, w, h, round(y), round(a), round(b), orient="H", tokens=scaled_tokens, h_row=h_row), 4) for a, b in zip(x_work, x_work[1:])) for y in y_work) if len(x_work) >= 2 and len(y_work) >= 2 else ()
    v_probs = tuple(tuple(round(_segment_prob_along_axis(v_raw, v_closed, h, w, round(x), round(a), round(b), orient="V", tokens=scaled_tokens, h_row=h_row), 4) for x in x_work) for a, b in zip(y_work, y_work[1:])) if len(x_work) >= 2 and len(y_work) >= 2 else ()
    h_segs = _snap_and_join_segments(_extract_runs(h_closed, w, h, "H", min_len=max(16, int(w * 0.04))), snap_tol=eff_tol, join_tol=14.0, prob=0.88, source="cv")
    v_segs = _snap_and_join_segments(_extract_runs(v_closed, h, w, "V", min_len=max(16, int(h * 0.03))), snap_tol=eff_tol, join_tol=14.0, prob=0.88, source="cv")
    out_segs = tuple(Segment(s.orientation, s.x0 * sx, s.y0 * sy, s.x1 * sx, s.y1 * sy, s.thickness, s.kind, s.dashed, s.prob, s.source) for s in (h_segs + v_segs))
    full_bin = lines_bin.resize((orig_w, orig_h), Image.Resampling.NEAREST) if (w, h) != (orig_w, orig_h) else lines_bin
    return CvGridEvidence(
        x_axes=tuple(x * sx for x in x_work), y_axes=tuple(y * sy for y in y_work),
        h_probs=h_probs, v_probs=v_probs, segments=out_segs,
        branch_a_summary=ba_summary, branch_b_summary=bb_summary, lines_bin=full_bin,
    )


def extract_edge_features(edge_ctx: dict[str, Any]) -> tuple[float, ...]:
    """Return the exact 14-feature vector consumed by the L4 edge classifier."""
    p_vec = float(edge_ctx.get("p_vec", 0.0))
    vec_obs = 1.0 if edge_ctx.get("vec_observed", False) else 0.0
    p_cv = float(edge_ctx.get("p_cv", 0.0))
    p_tsr = float(edge_ctx.get("p_tsr", 0.0))
    p_ws = float(edge_ctx.get("p_ws", 0.0))
    ink = float(edge_ctx.get("ink_density", p_cv))
    cont = float(edge_ctx.get("continuity_ratio", p_cv))
    dashed = 1.0 if edge_ctx.get("dashed", False) else 0.0
    tok_cut = float(edge_ctx.get("token_cut_ratio", 0.0))
    gap_r = float(edge_ctx.get("gap_ratio", 1.0 - cont))
    neigh = float(edge_ctx.get("neighbor_support", 0.0))
    align = float(edge_ctx.get("border_align", 0.0))
    norm_len = float(edge_ctx.get("norm_length", 0.5))
    active = [p for p in (p_vec if vec_obs > 0.5 else None, p_cv, p_tsr, p_ws) if p is not None and p > 0.0]
    agreement = (sum(1 for p in active if p >= 0.5) / max(1, len(active))) if active else 0.0
    return (
        p_vec, vec_obs, p_cv, p_tsr, p_ws, ink, cont,
        dashed, tok_cut, gap_r, neigh, align, norm_len, agreement,
    )
