"""CV/LSD line extraction and edge feature extraction composing vector_channel and cv_line_probes."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from PIL import Image

from adapters.common.bbox import token_cut_ratio as _token_cut_ratio
from adapters.common.cc import (
    morph_close_1d_horizontal as _morph_close_1d_horizontal,
)
from adapters.common.cc import (
    morph_open_1d_horizontal as _morph_open_1d_horizontal,
)
from adapters.common.cc import (
    transpose_bytes as _transpose_bytes,
)
from adapters.ocr.contracts.grid import P_VEC_DEFAULT, Segment
from adapters.ocr.detection.channels.cv_line_probes import (
    DEFAULT_CV_POLICY,
    SHEAR_SLOPES,
    _sharp_slanted_columns,
    probe_band_vertical_axes,
    probe_tilted_vertical_axes,
    sheared_v_prob,
)
from adapters.ocr.detection.channels.cv_morph import (
    CV_SPAN_GAP_FACTOR,
    CV_SPAN_PSI_CUT_MAX,
    _cluster_coords,
    _detect_axis_candidates,
    _extract_runs,
    _segment_prob_along_axis,
    _snap_and_join_segments,
)
from adapters.ocr.detection.channels.vector_channel import (
    CHANNEL_A_JOIN_PT,
    CHANNEL_A_MAX_SEGMENTS,
    CHANNEL_A_MAX_THICKNESS_PT,
    CHANNEL_A_MIN_ASPECT,
    CHANNEL_A_MIN_OPACITY,
    CHANNEL_A_SNAP_PT,
    CV_MAX_COLS,
    CV_MAX_ROWS,
    ChannelAResult,
    normalize_channel_a_segments,
    vector_prob_grid,
)
from adapters.ocr.detection.config import CvLinePolicy
from adapters.ocr.geometry.color import nick_binarize_lines_only, run_branch_a, run_branch_b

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
class CvGridEvidence:
    x_axes: tuple[float, ...]
    y_axes: tuple[float, ...]
    h_probs: tuple[tuple[float, ...], ...]
    v_probs: tuple[tuple[float, ...], ...]
    segments: tuple[Segment, ...]
    branch_a_summary: dict[str, Any]
    branch_b_summary: dict[str, Any]
    lines_bin: Image.Image


def _prepare_lines_bin(image: Image.Image, policy: CvLinePolicy) -> tuple[Image.Image, dict[str, Any], dict[str, Any]]:
    from PIL import Image, ImageFilter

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
        work = gray.filter(ImageFilter.MinFilter(3)).resize(
            (max(16, int(round(orig_w * sc))), max(16, int(round(orig_h * sc)))),
            Image.Resampling.BOX,
        )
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
    h_raw: bytes,
    v_raw: bytes,
    h_closed: bytearray,
    v_closed: bytearray,
    w: int,
    h: int,
    x_work: Sequence[float],
    y_work: Sequence[float],
    scaled_tokens: Sequence[Any],
    shear_slope: float,
) -> tuple[tuple[tuple[float, ...], ...], tuple[tuple[float, ...], ...]]:
    if len(x_work) < 2 or len(y_work) < 2:
        return (), ()
    diffs_y = sorted(b - a for a, b in zip(y_work, y_work[1:], strict=False) if b > a)
    h_row = diffs_y[len(diffs_y) // 2] if diffs_y else 20.0
    y_mid = 0.5 * (y_work[0] + y_work[-1])
    h_probs = tuple(
        tuple(
            round(
                _segment_prob_along_axis(
                    h_raw, h_closed, w, h, round(y), round(a), round(b), orient="H", tokens=scaled_tokens, h_row=h_row
                ),
                4,
            )
            for a, b in zip(x_work, x_work[1:], strict=False)
        )
        for y in y_work
    )
    v_probs = tuple(
        tuple(
            round(
                max(
                    _segment_prob_along_axis(
                        v_raw,
                        v_closed,
                        h,
                        w,
                        round(x),
                        round(a),
                        round(b),
                        orient="V",
                        tokens=scaled_tokens,
                        h_row=h_row,
                    ),
                    sheared_v_prob(h_raw, w, h, x, a, b, slope=shear_slope, y_mid=y_mid)
                    if (abs(shear_slope) > 0.0 or (b - a) >= 18)
                    else 0.0,
                ),
                4,
            )
            for x in x_work
        )
        for a, b in zip(y_work, y_work[1:], strict=False)
    )
    return h_probs, v_probs


def _synthesize_short_v_segs(
    raw_v_segs: list[Segment],
    v_probs: Sequence[Sequence[float]],
    x_work: Sequence[float],
    y_work: Sequence[float],
    h: int,
    eff_tol: float,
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
                if (
                    (ri - r0) <= 3
                    and 14.0 <= (yb - ya) <= max_synth_h
                    and not any(abs(s.x0 - x_pos) <= cov_tol and s.y1 > ya + 2.0 and s.y0 < yb - 2.0 for s in base_v)
                ):
                    raw_v_segs.append(Segment("V", x_pos, ya, x_pos, yb, 1.0, "stroke", False, 0.85, "cv_probe"))
                r0 = None
    return raw_v_segs


def extract_cv_lines(
    image: Image.Image,
    *,
    tokens: Sequence[Any] = (),
    dpi: int = 300,
    max_cols: int = CV_MAX_COLS,
    max_rows: int = CV_MAX_ROWS,
    cluster_tol_px: float = CV_CLUSTER_TOL_PX,
    policy: CvLinePolicy = DEFAULT_CV_POLICY,
) -> CvGridEvidence:
    """Extract stamp-suppressed CV/LSD table rules via 1D morphological opening and gap probes."""
    del dpi
    orig_w, orig_h = image.size
    lines_bin, ba_summary, bb_summary = _prepare_lines_bin(image, policy)
    w, h = lines_bin.size
    sx, sy = orig_w / float(max(1, w)), orig_h / float(max(1, h))
    scaled_tokens = [
        (
            t[0] if not hasattr(t, "box") else t.token_id,
            ((b := (t.box if hasattr(t, "box") else t[1]))[0] / sx, b[1] / sy, b[2] / sx, b[3] / sy),
            t.text if hasattr(t, "text") else t[2],
        )
        for t in tokens
    ]
    h_raw = _mask_page_borders(lines_bin, orig_w, orig_h)
    v_raw = _transpose_bytes(h_raw, w, h)
    k_h = max(24, int(w * 0.04)) if min(w, h) >= 300 else max(12, int(w * 0.12))
    k_v = max(18, int(h * 0.022)) if min(w, h) >= 300 else max(12, int(h * 0.12))
    h_closed = _morph_open_1d_horizontal(_morph_close_1d_horizontal(h_raw, w, h, k=7), w, h, k_h)
    v_closed = _morph_open_1d_horizontal(_morph_close_1d_horizontal(v_raw, h, w, k=11), h, w, k_v)
    eff_tol = max(cluster_tol_px, max(w, h) * 0.003)
    y_work = _detect_axis_candidates(
        h_raw, h_closed, w, h, "H", min_coverage=0.14, tol=eff_tol, max_axes=max_rows, tokens=scaled_tokens
    )
    x_work = _detect_axis_candidates(v_raw, v_closed, h, w, "V", min_coverage=0.04, tol=eff_tol, max_axes=max_cols)
    shear_slope = 0.0
    if len(y_work) >= 2:
        shear_slope, x_work = probe_tilted_vertical_axes(h_raw, w, h, y_work, x_work, tol=eff_tol, policy=policy)
        x_work = probe_band_vertical_axes(
            h_raw, w, h, y_work, x_work, tol=eff_tol, tokens=scaled_tokens, policy=policy
        )[:max_cols]
    h_probs, v_probs = _compute_axis_probs(
        h_raw, v_raw, h_closed, v_closed, w, h, x_work, y_work, scaled_tokens, shear_slope
    )
    h_segs = _snap_and_join_segments(
        _extract_runs(h_closed, w, h, "H", min_len=max(16, int(w * 0.04))),
        snap_tol=eff_tol,
        join_tol=14.0,
        prob=0.88,
        source="cv",
    )
    raw_v = _synthesize_short_v_segs(
        _extract_runs(v_closed, h, w, "V", min_len=max(16, int(h * 0.03))), v_probs, x_work, y_work, h, eff_tol
    )
    v_segs = _snap_and_join_segments(raw_v, snap_tol=eff_tol, join_tol=14.0, prob=0.88, source="cv")
    out_segs = tuple(
        Segment(
            s.orientation, s.x0 * sx, s.y0 * sy, s.x1 * sx, s.y1 * sy, s.thickness, s.kind, s.dashed, s.prob, s.source
        )
        for s in (h_segs + v_segs)
    )
    from PIL import Image

    full_bin = lines_bin.resize((orig_w, orig_h), Image.Resampling.NEAREST) if (w, h) != (orig_w, orig_h) else lines_bin
    return CvGridEvidence(
        tuple(x * sx for x in x_work),
        tuple(y * sy for y in y_work),
        h_probs,
        v_probs,
        out_segs,
        ba_summary,
        bb_summary,
        full_bin,
    )


def extract_edge_features(edge_ctx: dict[str, Any]) -> tuple[float, ...]:
    """Return the exact 14-feature vector consumed by the L4 edge classifier."""
    p_vec = float(edge_ctx.get("p_vec", 0.0))
    vec_obs = 1.0 if edge_ctx.get("vec_observed", False) else 0.0
    p_cv, p_tsr, p_ws = (
        float(edge_ctx.get("p_cv", 0.0)),
        float(edge_ctx.get("p_tsr", 0.0)),
        float(edge_ctx.get("p_ws", 0.0)),
    )
    ink, cont = float(edge_ctx.get("ink_density", p_cv)), float(edge_ctx.get("continuity_ratio", p_cv))
    active = [p for p in (p_vec if vec_obs > 0.5 else None, p_cv, p_tsr, p_ws) if p is not None and p > 0.0]
    agreement = (sum(1 for p in active if p >= 0.5) / max(1, len(active))) if active else 0.0
    return (
        p_vec,
        vec_obs,
        p_cv,
        p_tsr,
        p_ws,
        ink,
        cont,
        1.0 if edge_ctx.get("dashed", False) else 0.0,
        float(edge_ctx.get("token_cut_ratio", 0.0)),
        float(edge_ctx.get("gap_ratio", 1.0 - cont)),
        float(edge_ctx.get("neighbor_support", 0.0)),
        float(edge_ctx.get("border_align", 0.0)),
        float(edge_ctx.get("norm_length", 0.5)),
        agreement,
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
    "SHEAR_SLOPES",
    "ChannelAResult",
    "CvGridEvidence",
    "Segment",
    "_cluster_coords",
    "_detect_axis_candidates",
    "_extract_runs",
    "_morph_close_1d_horizontal",
    "_morph_open_1d_horizontal",
    "_segment_prob_along_axis",
    "_sharp_slanted_columns",
    "_snap_and_join_segments",
    "_token_cut_ratio",
    "_transpose_bytes",
    "extract_cv_lines",
    "extract_edge_features",
    "normalize_channel_a_segments",
    "probe_band_vertical_axes",
    "probe_tilted_vertical_axes",
    "sheared_v_prob",
    "vector_prob_grid",
]
