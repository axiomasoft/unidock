"""Decomposed CV/LSD line extraction, Channel A normalization, and slanted gap probes."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageFilter

from adapters.common.bbox import token_cut_ratio as _token_cut_ratio
from adapters.common.cc import (
    morph_close_1d_horizontal as _morph_close_1d_horizontal,
    morph_open_1d_horizontal as _morph_open_1d_horizontal,
    transpose_bytes as _transpose_bytes,
)
from adapters.ocr.contracts.grid import P_VEC_DEFAULT, Segment
from adapters.ocr.detection.config import CvLinePolicy
from adapters.ocr.geometry.color import nick_binarize_lines_only, run_branch_a, run_branch_b
from adapters.ocr.detection.channels.cv_morph import (
    CV_SPAN_GAP_FACTOR,
    CV_SPAN_PSI_CUT_MAX,
    _cluster_coords,
    _detect_axis_candidates,
    _extract_runs,
    _segment_prob_along_axis,
    _snap_and_join_segments,
)

CHANNEL_A_MAX_SEGMENTS = 50_000
CHANNEL_A_SNAP_PT = 1.5
CHANNEL_A_JOIN_PT = 2.5
CHANNEL_A_MAX_THICKNESS_PT = 3.5
CHANNEL_A_MIN_ASPECT = 4.0
CHANNEL_A_MIN_OPACITY = 0.1
CV_MAX_COLS = 128
CV_MAX_ROWS = 512
CV_CLUSTER_TOL_PX = 3.5
DEFAULT_CV_POLICY = CvLinePolicy()
SHEAR_SLOPES = DEFAULT_CV_POLICY.shear_slopes

EDGE_FEATURE_NAMES: tuple[str, ...] = (
    "p_vec", "vec_observed", "p_cv", "p_tsr", "p_ws", "ink_density",
    "continuity_ratio", "dashed_flag", "token_cut_ratio", "gap_ratio",
    "neighbor_support", "border_align", "norm_length", "channel_agreement",
)


@dataclass(frozen=True)
class ChannelAResult:
    status: str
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


def sheared_v_prob(
    raw_ink: bytes, w: int, h: int, x0: float, y0: float, y1: float, *, slope: float = 0.0, y_mid: float = 0.0,
) -> float:
    """Compute vertical stroke probability along a slanted line `x(y) = x0 + slope*(y - y_mid)`."""
    iy0, iy1 = max(0, int(round(y0))), min(h, int(round(y1)))
    span = iy1 - iy0
    if span <= 4:
        return 0.0
    hits = max_gap = cur_gap = 0
    for y in range(iy0, iy1):
        cx, row = int(round(x0 + slope * (y - y_mid))), y * w
        if any(0 <= cx + dx < w and raw_ink[row + cx + dx] == 0 for dx in (-2, -1, 0, 1, 2)):
            hits += 1
            max_gap = max(max_gap, cur_gap)
            cur_gap = 0
        else:
            cur_gap += 1
    max_gap = max(max_gap, cur_gap)
    ratio = hits / span
    if ratio >= 0.72:
        return min(0.99, 0.78 + 0.21 * ratio)
    if ratio >= 0.45 and max_gap <= max(10, int(0.25 * span)):
        return min(0.88, 0.48 + 0.42 * ratio)
    return max(0.0, 0.45 * ratio)


def _sharp_slanted_columns(
    raw_ink: bytes, w: int, h: int, y_top: int, y_bot: int, *,
    slope: float, min_ratio: float, tol: float, require_continuous_run: int = 0,
    x_lo: int = 0, x_hi: int | None = None,
) -> tuple[list[float], int]:
    span = y_bot - y_top
    if span < 14:
        return [], 0
    lo_x = max(0, x_lo)
    hi_x = w if x_hi is None else min(w, x_hi)
    if hi_x - lo_x < 12:
        return [], 0
    y_mid = 0.5 * (y_top + y_bot)
    min_hits = max(12, int(span * min_ratio))
    proj = [0] * w
    longest_run = [0] * w if require_continuous_run > 0 else []
    cur_run = [0] * w if require_continuous_run > 0 else []
    for y in range(y_top, y_bot):
        row, shift = y * w, slope * (y - y_mid)
        for x0 in range(lo_x, hi_x):
            xx = int(round(x0 + shift))
            if 0 <= xx < w and raw_ink[row + xx] == 0:
                proj[x0] += 1
                if require_continuous_run > 0:
                    cur_run[x0] += 1
                    if cur_run[x0] > longest_run[x0]:
                        longest_run[x0] = cur_run[x0]
            elif require_continuous_run > 0:
                cur_run[x0] = 0
    hits: list[float] = []
    for x in range(lo_x, hi_x):
        val = max(proj[max(0, x - 1) : min(w, x + 2)])
        if val < min_hits:
            continue
        if require_continuous_run > 0 and max(longest_run[max(0, x - 1) : min(w, x + 2)]) < require_continuous_run:
            continue
        left_n = [proj[nx] for nx in (x - 6, x - 5, x - 4) if 0 <= nx < w]
        right_n = [proj[nx] for nx in (x + 4, x + 5, x + 6) if 0 <= nx < w]
        nbr = max((sum(left_n) / len(left_n)) if left_n else 0.0, (sum(right_n) / len(right_n)) if right_n else 0.0)
        if val >= max(float(min_hits), 2.4 * nbr):
            hits.append(float(x))
    cols = _cluster_coords(hits, tol)
    return cols, sum(proj[max(0, min(w - 1, int(round(cx))))] for cx in cols)


def probe_tilted_vertical_axes(
    raw_ink: bytes, w: int, h: int, y_axes: Sequence[float], existing_x: Sequence[float], *,
    tol: float, policy: CvLinePolicy = DEFAULT_CV_POLICY,
) -> tuple[float, list[float]]:
    """Recover locally tilted vertical rules when a ruled band has `< 6` vertical axes."""
    if len(y_axes) < 2:
        return 0.0, list(existing_x)
    y_top, y_bot = max(0, int(round(y_axes[0]))), min(h, int(round(y_axes[-1])))
    span = y_bot - y_top
    if span < 60 or len(existing_x) >= 6:
        return 0.0, list(existing_x)
    best_slope, best_cols, best_rank = 0.0, [], (len(existing_x), -1)
    min_run = max(20, int(span * 0.25))
    for slope in policy.shear_slopes:
        cols, psum = _sharp_slanted_columns(raw_ink, w, h, y_top, y_bot, slope=slope, min_ratio=0.55, tol=max(tol, 5.0), require_continuous_run=min_run)
        if len(cols) <= 12 and len(cols) >= 3 and (len(cols), psum) > best_rank:
            best_slope, best_cols, best_rank = slope, cols, (len(cols), psum)
    if len(best_cols) < 3 or len(best_cols) <= len(existing_x):
        return 0.0, list(existing_x)
    return best_slope, _cluster_coords([*existing_x, *best_cols], max(tol, 5.0))


def _probe_wide_x_gaps(
    raw_ink: bytes, w: int, h: int, y_axes: Sequence[float], existing_x: Sequence[float], *,
    tol: float, tokens: Sequence[Any], policy: CvLinePolicy,
) -> list[float]:
    if len(existing_x) < 2 or len(y_axes) < 2:
        return []
    t_span = max(1.0, existing_x[-1] - existing_x[0])
    ya, yb = max(0, int(round(y_axes[0]))), min(h, int(round(y_axes[-1])))
    span = yb - ya
    if span < 20:
        return []
    y_mid = 0.5 * (ya + yb)
    added: list[float] = []
    min_run = max(20, int(span * 0.55))
    for left_x, right_x in zip(existing_x, existing_x[1:]):
        if (right_x - left_x) / t_span <= policy.wide_gap_ratio:
            continue
        x_lo, x_hi = int(round(left_x + max(tol, 12.0))), int(round(right_x - max(tol, 12.0)))
        if x_hi - x_lo < 24:
            continue
        best_cols: list[float] = []
        best_slope, best_rank = 0.0, (0, -1)
        for sl in policy.band_slopes:
            cols, psum = _sharp_slanted_columns(
                raw_ink, w, h, ya, yb, slope=sl, min_ratio=policy.slanted_probe_min_ratio,
                tol=max(tol, 5.0), require_continuous_run=min_run, x_lo=x_lo, x_hi=x_hi,
            )
            if cols and (len(cols), psum) > best_rank:
                best_cols, best_slope, best_rank = cols, sl, (len(cols), psum)
        for cx in best_cols:
            vp = sheared_v_prob(raw_ink, w, h, cx, float(ya), float(yb), slope=best_slope, y_mid=y_mid)
            if vp < 0.85:
                continue
            if tokens and vp < 0.90 and _token_cut_ratio("V", cx, float(ya), float(yb), tokens) > policy.slanted_probe_max_cut:
                continue
            if not any(abs(cx - ex) <= max(tol, 8.0) for ex in (*existing_x, *added)):
                added.append(cx)
    return added


def probe_band_vertical_axes(
    raw_ink: bytes, w: int, h: int, y_axes: Sequence[float], existing_x: Sequence[float], *,
    tol: float, tokens: Sequence[Any] = (), policy: CvLinePolicy = DEFAULT_CV_POLICY,
) -> list[float]:
    """Recover continuous short vertical dividers in headers, 2-row tables, and wide column gaps."""
    if len(y_axes) < 2:
        return list(existing_x)
    added = _probe_wide_x_gaps(raw_ink, w, h, y_axes, existing_x, tol=tol, tokens=tokens, policy=policy)
    n_rows = len(y_axes) - 1
    bands: list[tuple[int, int, tuple[float, ...]]] = []
    if n_rows <= 4:
        bands.append((max(0, int(round(y_axes[0]))), min(h, int(round(y_axes[-1]))), (-0.010, 0.0, 0.010)))
    has_wide_gap = len(existing_x) < 3 or (
        (max(b - a for a, b in zip(existing_x, existing_x[1:])) / max(1.0, existing_x[-1] - existing_x[0])) > policy.wide_gap_ratio
    )
    if has_wide_gap:
        for r in range(min(3, n_rows)):
            ya, yb = int(round(y_axes[r])), int(round(y_axes[r + 1]))
            if yb - ya >= 18:
                bands.append((max(0, ya), min(h, yb), (0.0,)))
        if n_rows >= 2 and (y_axes[2] - y_axes[0]) >= 24:
            bands.append((max(0, int(round(y_axes[0]))), min(h, int(round(y_axes[2]))), (-0.010, 0.0, 0.010)))
        if n_rows >= 3 and (y_axes[3] - y_axes[0]) >= 32:
            bands.append((max(0, int(round(y_axes[0]))), min(h, int(round(y_axes[3]))), (0.0,)))
    for ya, yb, slopes in bands:
        span = yb - ya
        if span < 18:
            continue
        best_cols: list[float] = []
        best_slope, best_rank = 0.0, (0, -1)
        for sl in slopes:
            c_try, psum = _sharp_slanted_columns(raw_ink, w, h, ya, yb, slope=sl, min_ratio=0.78, tol=max(tol, 5.0), require_continuous_run=max(14, int(span * 0.68)))
            if 3 <= len(c_try) <= 24 and (len(c_try), psum) > best_rank:
                best_cols, best_slope, best_rank = c_try, sl, (len(c_try), psum)
        y_mid = 0.5 * (ya + yb)
        for cx in best_cols:
            if tokens and sheared_v_prob(raw_ink, w, h, cx, float(ya), float(yb), slope=best_slope, y_mid=y_mid) < 0.94 and _token_cut_ratio("V", cx, float(ya), float(yb), tokens) > 0.25:
                continue
            if (
                n_rows > 4
                and tokens
                and sheared_v_prob(raw_ink, w, h, cx, float(y_axes[0]), float(y_axes[-1]), slope=best_slope, y_mid=0.5 * (y_axes[0] + y_axes[-1])) < 0.50
                and _token_cut_ratio("V", cx, float(y_axes[0]), float(y_axes[-1]), tokens) > 0.15
            ):
                continue
            if not any(abs(cx - ex) <= max(tol, 6.0) for ex in (*existing_x, *added)):
                added.append(cx)
    if not added or len(existing_x) + len(added) > max(24, len(existing_x) + 12):
        return list(existing_x)
    return _cluster_coords([*existing_x, *added], max(tol, 4.0))


def _map_pt(x_pt: float, y_pt: float, pdf_to_px: Callable[[float, float], tuple[float, float]] | None, dpi: int, crop_box: Sequence[float] | None) -> tuple[float, float]:
    if pdf_to_px is not None:
        return pdf_to_px(x_pt, y_pt)
    scale = dpi / 72.0
    if crop_box is not None and len(crop_box) == 4:
        x0, y0, _x1, y1 = (float(v) for v in crop_box)
        return (x_pt - x0) * scale, (y1 - y0 - (y_pt - y0)) * scale
    return x_pt * scale, y_pt * scale


def normalize_channel_a_segments(
    operators: dict[str, Any] | None, *, pdf_to_px: Callable[[float, float], tuple[float, float]] | None = None,
    dpi: int = 300, crop_box: Sequence[float] | None = None, snap_pt: float = CHANNEL_A_SNAP_PT,
    join_pt: float = CHANNEL_A_JOIN_PT, max_segments: int = CHANNEL_A_MAX_SEGMENTS,
) -> ChannelAResult:
    """Normalize Rust Gatekeeper Channel A vector segments into pixel space with fail-closed overflow."""
    if not isinstance(operators, dict):
        return ChannelAResult("unobserved", (), (), (), 0)
    raw_list = operators.get("channel_a_segments")
    if operators.get("channel_a_status") != "ok" or not isinstance(raw_list, list) or not raw_list or len(raw_list) > max_segments:
        return ChannelAResult("unobserved", (), (), (), len(raw_list) if isinstance(raw_list, list) else 0)
    filtered_pt: list[Segment] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        orient = str(item.get("o") or item.get("orientation") or "").upper()
        if orient not in ("H", "V") or float(item.get("alpha", item.get("opacity", 1.0))) <= CHANNEL_A_MIN_OPACITY:
            continue
        x0, x1 = sorted((float(item.get("x0", 0.0)) / 1000.0, float(item.get("x1", 0.0)) / 1000.0))
        y0, y1 = sorted((float(item.get("y0", 0.0)) / 1000.0, float(item.get("y1", 0.0)) / 1000.0))
        length_pt = (x1 - x0) if orient == "H" else (y1 - y0)
        eff_thick = max(float(item.get("t", item.get("thickness", 1000.0))) / 1000.0, (y1 - y0) if orient == "H" else (x1 - x0))
        kind = str(item.get("k") or item.get("kind") or "stroke")
        if length_pt < 4.0 or (kind == "fill" and (eff_thick > CHANNEL_A_MAX_THICKNESS_PT or (length_pt / max(eff_thick, 1e-6)) < CHANNEL_A_MIN_ASPECT)):
            continue
        filtered_pt.append(Segment(orient, x0, y0, x1, y1, max(eff_thick, 0.25), kind, bool(item.get("d", item.get("dashed", False))), P_VEC_DEFAULT, "vec"))
    joined_pt = _snap_and_join_segments(filtered_pt, snap_tol=snap_pt, join_tol=join_pt, prob=P_VEC_DEFAULT, source="vec")
    if not joined_pt:
        return ChannelAResult("unobserved", (), (), (), len(raw_list))
    scale = dpi / 72.0
    px_segs: list[Segment] = []
    for s in joined_pt:
        p0, p1 = _map_pt(s.x0, s.y0, pdf_to_px, dpi, crop_box), _map_pt(s.x1, s.y1, pdf_to_px, dpi, crop_box)
        if s.orientation == "H":
            px_y = 0.5 * (p0[1] + p1[1])
            px_segs.append(Segment("H", min(p0[0], p1[0]), px_y, max(p0[0], p1[0]), px_y, s.thickness * scale, s.kind, s.dashed, P_VEC_DEFAULT, "vec"))
        else:
            px_x = 0.5 * (p0[0] + p1[0])
            px_segs.append(Segment("V", px_x, min(p0[1], p1[1]), px_x, max(p0[1], p1[1]), s.thickness * scale, s.kind, s.dashed, P_VEC_DEFAULT, "vec"))
    xs = tuple(_cluster_coords([s.coord for s in px_segs if s.orientation == "V"], snap_pt * scale, max_count=CV_MAX_COLS))
    ys = tuple(_cluster_coords([s.coord for s in px_segs if s.orientation == "H"], snap_pt * scale, max_count=CV_MAX_ROWS))
    return ChannelAResult("ok", tuple(px_segs), xs, ys, len(raw_list))


def _prepare_lines_bin(image: Image.Image, policy: CvLinePolicy) -> tuple[Image.Image, dict[str, Any], dict[str, Any]]:
    orig_w, orig_h = image.size
    if image.mode != "L":
        ba = run_branch_a(image)
        bb = run_branch_b(image, ba)
        gray, ba_sum, bb_sum = bb.ocr_gray, ba.to_summary_dict(), bb.to_summary_dict()
    else:
        gray = image
        ba_sum = {"chromatic_mask_ratio": 0.0, "seal_detector_triggered": False, "seals_count": 0}
        bb_sum = {"stamp_suppressed": False, "nmf_applied": False, "bg_normalized": False, "nick_lines_only": True}
    if max(orig_w, orig_h) > policy.max_work_dim:
        sc = policy.max_work_dim / float(max(orig_w, orig_h))
        work = gray.filter(ImageFilter.MinFilter(3)).resize((max(16, int(round(orig_w * sc))), max(16, int(round(orig_h * sc)))), Image.Resampling.BOX)
    else:
        work = gray
    return nick_binarize_lines_only(work, window=15, k=-0.15), ba_sum, bb_sum


def _mask_page_borders(lines_bin: Image.Image, orig_w: int, orig_h: int) -> bytes:
    w, h = lines_bin.size
    raw_buf = bytearray(lines_bin.tobytes())
    if min(orig_w, orig_h) >= 600:
        mx, my = max(4, int(w * 0.018)), max(4, int(h * 0.018))
        for y in range(my):
            raw_buf[y * w : (y + 1) * w] = b"\xff" * w
            raw_buf[(h - 1 - y) * w : (h - y) * w] = b"\xff" * w
        for y in range(my, h - my):
            row = y * w
            raw_buf[row : row + mx] = b"\xff" * mx
            raw_buf[row + w - mx : row + w] = b"\xff" * mx
    return bytes(raw_buf)


def _compute_axis_probs(
    h_raw: bytes, v_raw: bytes, h_closed: bytearray, v_closed: bytearray, w: int, h: int,
    x_work: Sequence[float], y_work: Sequence[float], scaled_tokens: Sequence[Any], shear_slope: float,
) -> tuple[tuple[tuple[float, ...], ...], tuple[tuple[float, ...], ...]]:
    if len(x_work) < 2 or len(y_work) < 2:
        return (), ()
    diffs_y = sorted(b - a for a, b in zip(y_work, y_work[1:]) if b > a)
    h_row = diffs_y[len(diffs_y) // 2] if diffs_y else 20.0
    y_mid = 0.5 * (y_work[0] + y_work[-1])
    h_probs = tuple(
        tuple(round(_segment_prob_along_axis(h_raw, h_closed, w, h, round(y), round(a), round(b), orient="H", tokens=scaled_tokens, h_row=h_row), 4) for a, b in zip(x_work, x_work[1:]))
        for y in y_work
    )
    v_probs = tuple(
        tuple(
            round(max(
                _segment_prob_along_axis(v_raw, v_closed, h, w, round(x), round(a), round(b), orient="V", tokens=scaled_tokens, h_row=h_row),
                sheared_v_prob(h_raw, w, h, x, a, b, slope=shear_slope, y_mid=y_mid) if (abs(shear_slope) > 0.0 or (b - a) >= 18) else 0.0,
            ), 4)
            for x in x_work
        )
        for a, b in zip(y_work, y_work[1:])
    )
    return h_probs, v_probs


def _synthesize_short_v_segs(
    raw_v_segs: list[Segment], v_probs: Sequence[Sequence[float]], x_work: Sequence[float], y_work: Sequence[float], h: int, eff_tol: float,
) -> list[Segment]:
    if not (v_probs and len(x_work) >= 2 and len(y_work) >= 2):
        return raw_v_segs
    cov_tol, max_synth_h, base_v = max(eff_tol, 5.0), 0.14 * h, list(raw_v_segs)
    for ci, x_pos in enumerate(x_work):
        r0 = None
        for ri in range(len(v_probs) + 1):
            strong = ri < len(v_probs) and ci < len(v_probs[ri]) and v_probs[ri][ci] >= 0.65
            if strong and r0 is None:
                r0 = ri
            elif not strong and r0 is not None:
                ya, yb = y_work[r0], y_work[ri]
                if (ri - r0) <= 3 and 14.0 <= (yb - ya) <= max_synth_h and not any(abs(s.x0 - x_pos) <= cov_tol and s.y1 > ya + 2.0 and s.y0 < yb - 2.0 for s in base_v):
                    raw_v_segs.append(Segment("V", x_pos, ya, x_pos, yb, 1.0, "stroke", False, 0.85, "cv_probe"))
                r0 = None
    return raw_v_segs


def extract_cv_lines(
    image: Image.Image, *, tokens: Sequence[Any] = (), dpi: int = 300,
    max_cols: int = CV_MAX_COLS, max_rows: int = CV_MAX_ROWS, cluster_tol_px: float = CV_CLUSTER_TOL_PX,
    policy: CvLinePolicy = DEFAULT_CV_POLICY,
) -> CvGridEvidence:
    """Extract stamp-suppressed CV/LSD table rules via 1D morphological opening and gap probes."""
    del dpi
    orig_w, orig_h = image.size
    lines_bin, ba_summary, bb_summary = _prepare_lines_bin(image, policy)
    w, h = lines_bin.size
    sx, sy = orig_w / float(max(1, w)), orig_h / float(max(1, h))
    scaled_tokens = [
        (t[0] if not hasattr(t, "box") else t.token_id, ((b := (t.box if hasattr(t, "box") else t[1]))[0] / sx, b[1] / sy, b[2] / sx, b[3] / sy), t.text if hasattr(t, "text") else t[2])
        for t in tokens
    ]
    h_raw = _mask_page_borders(lines_bin, orig_w, orig_h)
    v_raw = _transpose_bytes(h_raw, w, h)
    k_h = max(24, int(w * 0.04)) if min(w, h) >= 300 else max(12, int(w * 0.12))
    k_v = max(18, int(h * 0.022)) if min(w, h) >= 300 else max(12, int(h * 0.12))
    h_closed = _morph_open_1d_horizontal(_morph_close_1d_horizontal(h_raw, w, h, k=7), w, h, k_h)
    v_closed = _morph_open_1d_horizontal(_morph_close_1d_horizontal(v_raw, h, w, k=11), h, w, k_v)
    eff_tol = max(cluster_tol_px, max(w, h) * 0.003)
    y_work = _detect_axis_candidates(h_raw, h_closed, w, h, "H", min_coverage=0.14, tol=eff_tol, max_axes=max_rows, tokens=scaled_tokens)
    x_work = _detect_axis_candidates(v_raw, v_closed, h, w, "V", min_coverage=0.04, tol=eff_tol, max_axes=max_cols)
    shear_slope = 0.0
    if len(y_work) >= 2:
        shear_slope, x_work = probe_tilted_vertical_axes(h_raw, w, h, y_work, x_work, tol=eff_tol, policy=policy)
        x_work = probe_band_vertical_axes(h_raw, w, h, y_work, x_work, tol=eff_tol, tokens=scaled_tokens, policy=policy)[:max_cols]
    h_probs, v_probs = _compute_axis_probs(h_raw, v_raw, h_closed, v_closed, w, h, x_work, y_work, scaled_tokens, shear_slope)
    h_segs = _snap_and_join_segments(_extract_runs(h_closed, w, h, "H", min_len=max(16, int(w * 0.04))), snap_tol=eff_tol, join_tol=14.0, prob=0.88, source="cv")
    raw_v = _synthesize_short_v_segs(_extract_runs(v_closed, h, w, "V", min_len=max(16, int(h * 0.03))), v_probs, x_work, y_work, h, eff_tol)
    v_segs = _snap_and_join_segments(raw_v, snap_tol=eff_tol, join_tol=14.0, prob=0.88, source="cv")
    out_segs = tuple(Segment(s.orientation, s.x0 * sx, s.y0 * sy, s.x1 * sx, s.y1 * sy, s.thickness, s.kind, s.dashed, s.prob, s.source) for s in (h_segs + v_segs))
    full_bin = lines_bin.resize((orig_w, orig_h), Image.Resampling.NEAREST) if (w, h) != (orig_w, orig_h) else lines_bin
    return CvGridEvidence(tuple(x * sx for x in x_work), tuple(y * sy for y in y_work), h_probs, v_probs, out_segs, ba_summary, bb_summary, full_bin)


def extract_edge_features(edge_ctx: dict[str, Any]) -> tuple[float, ...]:
    """Return the exact 14-feature vector consumed by the L4 edge classifier."""
    p_vec = float(edge_ctx.get("p_vec", 0.0))
    vec_obs = 1.0 if edge_ctx.get("vec_observed", False) else 0.0
    p_cv, p_tsr, p_ws = float(edge_ctx.get("p_cv", 0.0)), float(edge_ctx.get("p_tsr", 0.0)), float(edge_ctx.get("p_ws", 0.0))
    ink, cont = float(edge_ctx.get("ink_density", p_cv)), float(edge_ctx.get("continuity_ratio", p_cv))
    active = [p for p in (p_vec if vec_obs > 0.5 else None, p_cv, p_tsr, p_ws) if p is not None and p > 0.0]
    agreement = (sum(1 for p in active if p >= 0.5) / max(1, len(active))) if active else 0.0
    return (
        p_vec, vec_obs, p_cv, p_tsr, p_ws, ink, cont,
        1.0 if edge_ctx.get("dashed", False) else 0.0, float(edge_ctx.get("token_cut_ratio", 0.0)),
        float(edge_ctx.get("gap_ratio", 1.0 - cont)), float(edge_ctx.get("neighbor_support", 0.0)),
        float(edge_ctx.get("border_align", 0.0)), float(edge_ctx.get("norm_length", 0.5)), agreement,
    )


__all__ = [
    "CHANNEL_A_JOIN_PT", "CHANNEL_A_MAX_SEGMENTS", "CHANNEL_A_MAX_THICKNESS_PT", "CHANNEL_A_MIN_ASPECT",
    "CHANNEL_A_MIN_OPACITY", "CHANNEL_A_SNAP_PT", "CV_CLUSTER_TOL_PX", "CV_MAX_COLS", "CV_MAX_ROWS",
    "CV_SPAN_GAP_FACTOR", "CV_SPAN_PSI_CUT_MAX", "EDGE_FEATURE_NAMES", "P_VEC_DEFAULT", "SHEAR_SLOPES",
    "ChannelAResult", "CvGridEvidence", "Segment", "_cluster_coords", "_detect_axis_candidates",
    "_extract_runs", "_morph_close_1d_horizontal", "_morph_open_1d_horizontal", "_segment_prob_along_axis",
    "_snap_and_join_segments", "_token_cut_ratio", "_transpose_bytes", "extract_cv_lines",
    "extract_edge_features", "normalize_channel_a_segments", "probe_band_vertical_axes",
    "probe_tilted_vertical_axes", "sheared_v_prob",
]
