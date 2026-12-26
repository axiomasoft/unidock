"""Channels A & B: normalized vector segments, RGB stamp-free CV/LSD lines, and 14 edge features."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageFilter

from adapters.ocr.geometry.color import nick_binarize_lines_only, run_branch_a, run_branch_b
from adapters.ocr.layout.cv_morph import (
    CV_SPAN_GAP_FACTOR,
    CV_SPAN_PSI_CUT_MAX,
    P_VEC_DEFAULT,
    Segment,
    _cluster_coords,
    _detect_axis_candidates,
    _extract_runs,
    _morph_close_1d_horizontal,
    _morph_open_1d_horizontal,
    _segment_prob_along_axis,
    _snap_and_join_segments,
    _token_cut_ratio,
    _transpose_bytes,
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


def _map_pt(
    x_pt: float,
    y_pt: float,
    pdf_to_px: Callable[[float, float], tuple[float, float]] | None,
    dpi: int,
    crop_box: Sequence[float] | None,
) -> tuple[float, float]:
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

    joined_pt = _snap_and_join_segments(filtered_pt, snap_tol=snap_pt, join_tol=join_pt, prob=P_VEC_DEFAULT, source="vec")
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
        (
            t[0] if not hasattr(t, "box") else t.token_id,
            (
                (t.box if hasattr(t, "box") else t[1])[0] / sx,
                (t.box if hasattr(t, "box") else t[1])[1] / sy,
                (t.box if hasattr(t, "box") else t[1])[2] / sx,
                (t.box if hasattr(t, "box") else t[1])[3] / sy,
            ),
            t.text if hasattr(t, "text") else t[2],
        )
        for t in tokens
    ]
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
    h_raw = bytes(raw_buf)
    v_raw = _transpose_bytes(h_raw, w, h)
    k_open_h = max(24, int(w * 0.04)) if min(w, h) >= 300 else max(12, int(w * 0.12))
    k_open_v = max(18, int(h * 0.022)) if min(w, h) >= 300 else max(12, int(h * 0.12))
    h_closed = _morph_open_1d_horizontal(_morph_close_1d_horizontal(h_raw, w, h, k=7), w, h, k_open_h)
    v_closed = _morph_open_1d_horizontal(_morph_close_1d_horizontal(v_raw, h, w, k=11), h, w, k_open_v)
    eff_tol = max(cluster_tol_px, max(w, h) * 0.003)
    y_work = _detect_axis_candidates(h_raw, h_closed, w, h, "H", min_coverage=0.14, tol=eff_tol, max_axes=max_rows, tokens=scaled_tokens)
    x_work = _detect_axis_candidates(v_raw, v_closed, h, w, "V", min_coverage=0.04, tol=eff_tol, max_axes=max_cols)
    from adapters.ocr.layout.cv_probes import probe_band_vertical_axes, probe_tilted_vertical_axes, sheared_v_prob

    shear_slope = 0.0
    if len(y_work) >= 2:
        shear_slope, x_work = probe_tilted_vertical_axes(h_raw, w, h, y_work, x_work, tol=eff_tol)
        x_work = probe_band_vertical_axes(h_raw, w, h, y_work, x_work, tol=eff_tol, tokens=scaled_tokens)
        if len(x_work) > max_cols:
            x_work = x_work[:max_cols]
    diffs_y = sorted(b - a for a, b in zip(y_work, y_work[1:]) if b > a)
    h_row = diffs_y[len(diffs_y) // 2] if diffs_y else 20.0
    y_mid_band = 0.5 * (y_work[0] + y_work[-1]) if len(y_work) >= 2 else 0.0
    h_probs = (
        tuple(
            tuple(
                round(_segment_prob_along_axis(h_raw, h_closed, w, h, round(y), round(a), round(b), orient="H", tokens=scaled_tokens, h_row=h_row), 4)
                for a, b in zip(x_work, x_work[1:])
            )
            for y in y_work
        )
        if len(x_work) >= 2 and len(y_work) >= 2
        else ()
    )
    if len(x_work) >= 2 and len(y_work) >= 2:
        vp_rows = []
        for a, b in zip(y_work, y_work[1:]):
            row_vals = []
            for x in x_work:
                p_orth = _segment_prob_along_axis(v_raw, v_closed, h, w, round(x), round(a), round(b), orient="V", tokens=scaled_tokens, h_row=h_row)
                p_band = sheared_v_prob(h_raw, w, h, x, a, b, slope=shear_slope, y_mid=y_mid_band) if (abs(shear_slope) > 0.0 or (b - a) >= 18) else 0.0
                row_vals.append(round(max(p_orth, p_band), 4))
            vp_rows.append(tuple(row_vals))
        v_probs = tuple(vp_rows)
    else:
        v_probs = ()
    h_segs = _snap_and_join_segments(_extract_runs(h_closed, w, h, "H", min_len=max(16, int(w * 0.04))), snap_tol=eff_tol, join_tol=14.0, prob=0.88, source="cv")
    raw_v_segs = _extract_runs(v_closed, h, w, "V", min_len=max(16, int(h * 0.03)))
    if v_probs and len(x_work) >= 2 and len(y_work) >= 2:
        # Synthesize only short vertical segments not already covered by extracted V runs.
        cov_tol = max(eff_tol, 5.0)
        max_synth_h = 0.14 * h
        base_v = list(raw_v_segs)
        for ci, x_pos in enumerate(x_work):
            r0 = None
            for ri in range(len(v_probs) + 1):
                strong = ri < len(v_probs) and ci < len(v_probs[ri]) and v_probs[ri][ci] >= 0.65
                if strong and r0 is None:
                    r0 = ri
                elif not strong and r0 is not None:
                    ya, yb = y_work[r0], y_work[ri]
                    if (ri - r0) <= 3 and 14.0 <= (yb - ya) <= max_synth_h:
                        covered = any(
                            abs(s.x0 - x_pos) <= cov_tol and s.y1 > ya + 2.0 and s.y0 < yb - 2.0
                            for s in base_v
                        )
                        if not covered:
                            raw_v_segs.append(Segment("V", x_pos, ya, x_pos, yb, 1.0, "stroke", False, 0.85, "cv_probe"))
                    r0 = None
    v_segs = _snap_and_join_segments(raw_v_segs, snap_tol=eff_tol, join_tol=14.0, prob=0.88, source="cv")
    out_segs = tuple(Segment(s.orientation, s.x0 * sx, s.y0 * sy, s.x1 * sx, s.y1 * sy, s.thickness, s.kind, s.dashed, s.prob, s.source) for s in (h_segs + v_segs))
    full_bin = lines_bin.resize((orig_w, orig_h), Image.Resampling.NEAREST) if (w, h) != (orig_w, orig_h) else lines_bin
    return CvGridEvidence(
        x_axes=tuple(x * sx for x in x_work),
        y_axes=tuple(y * sy for y in y_work),
        h_probs=h_probs,
        v_probs=v_probs,
        segments=out_segs,
        branch_a_summary=ba_summary,
        branch_b_summary=bb_summary,
        lines_bin=full_bin,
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


__all__ = [
    "CHANNEL_A_JOIN_PT",
    "CHANNEL_A_MAX_SEGMENTS",
    "CHANNEL_A_MAX_THICKNESS_PT",
    "CHANNEL_A_MIN_ASPECT",
    "CHANNEL_A_MIN_OPACITY",
    "CHANNEL_A_SNAP_PT",
    "CV_CLUSTER_TOL_PX",
    "CV_MAX_COLS",
    "CV_MAX_ROWS",
    "CV_SPAN_GAP_FACTOR",
    "CV_SPAN_PSI_CUT_MAX",
    "EDGE_FEATURE_NAMES",
    "P_VEC_DEFAULT",
    "ChannelAResult",
    "CvGridEvidence",
    "Segment",
    "_cluster_coords",
    "_detect_axis_candidates",
    "_extract_runs",
    "_morph_close_1d_horizontal",
    "_morph_open_1d_horizontal",
    "_segment_prob_along_axis",
    "_snap_and_join_segments",
    "_token_cut_ratio",
    "_transpose_bytes",
    "extract_cv_lines",
    "extract_edge_features",
    "normalize_channel_a_segments",
]
