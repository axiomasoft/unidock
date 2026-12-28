"""Channel A vector line segment normalization and canonical grid edge projection."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from adapters.ocr.contracts.grid import P_VEC_DEFAULT, Segment
from adapters.ocr.detection.channels.cv_morph import _cluster_coords, _snap_and_join_segments

CHANNEL_A_MAX_SEGMENTS = 50_000
CHANNEL_A_SNAP_PT = 1.5
CHANNEL_A_JOIN_PT = 2.5
CHANNEL_A_MAX_THICKNESS_PT = 3.5
CHANNEL_A_MIN_ASPECT = 4.0
CHANNEL_A_MIN_OPACITY = 0.1
CV_MAX_COLS = 128
CV_MAX_ROWS = 512


@dataclass(frozen=True)
class ChannelAResult:
    status: str
    segments: tuple[Segment, ...]
    x_axes_px: tuple[float, ...]
    y_axes_px: tuple[float, ...]
    raw_count: int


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
    raw_list = operators.get("channel_a_segments")
    if (
        operators.get("channel_a_status") != "ok"
        or not isinstance(raw_list, list)
        or not raw_list
        or len(raw_list) > max_segments
    ):
        return ChannelAResult("unobserved", (), (), (), len(raw_list) if isinstance(raw_list, list) else 0)
    filtered_pt: list[Segment] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        orient = str(item.get("o") or item.get("orientation") or "").upper()
        alpha_raw = item.get("alpha")
        if alpha_raw is None:
            alpha_raw = item.get("opacity", 1.0)
        if orient not in ("H", "V") or float(alpha_raw) <= CHANNEL_A_MIN_OPACITY:
            continue
        x0, x1 = sorted((float(item.get("x0", 0.0)) / 1000.0, float(item.get("x1", 0.0)) / 1000.0))
        y0, y1 = sorted((float(item.get("y0", 0.0)) / 1000.0, float(item.get("y1", 0.0)) / 1000.0))
        length_pt = (x1 - x0) if orient == "H" else (y1 - y0)
        thick_raw = item.get("t")
        if thick_raw is None:
            thick_raw = item.get("thickness", 1000.0)
        eff_thick = max(
            float(thick_raw) / 1000.0,
            (y1 - y0) if orient == "H" else (x1 - x0),
        )
        kind = str(item.get("k") or item.get("kind") or "stroke")
        if length_pt < 4.0 or (
            kind == "fill"
            and (eff_thick > CHANNEL_A_MAX_THICKNESS_PT or (length_pt / max(eff_thick, 1e-6)) < CHANNEL_A_MIN_ASPECT)
        ):
            continue
        filtered_pt.append(
            Segment(
                orient,
                x0,
                y0,
                x1,
                y1,
                max(eff_thick, 0.25),
                kind,
                bool(item.get("d", item.get("dashed", False))),
                P_VEC_DEFAULT,
                "vec",
            )
        )
    joined_pt = _snap_and_join_segments(
        filtered_pt, snap_tol=snap_pt, join_tol=join_pt, prob=P_VEC_DEFAULT, source="vec"
    )
    if not joined_pt:
        return ChannelAResult("unobserved", (), (), (), len(raw_list))
    scale = dpi / 72.0
    px_segs: list[Segment] = []
    for s in joined_pt:
        p0 = _map_pt(s.x0, s.y0, pdf_to_px, dpi, crop_box)
        p1 = _map_pt(s.x1, s.y1, pdf_to_px, dpi, crop_box)
        if s.orientation == "H":
            px_y = 0.5 * (p0[1] + p1[1])
            px_segs.append(
                Segment(
                    "H",
                    min(p0[0], p1[0]),
                    px_y,
                    max(p0[0], p1[0]),
                    px_y,
                    s.thickness * scale,
                    s.kind,
                    s.dashed,
                    P_VEC_DEFAULT,
                    "vec",
                )
            )
        else:
            px_x = 0.5 * (p0[0] + p1[0])
            px_segs.append(
                Segment(
                    "V",
                    px_x,
                    min(p0[1], p1[1]),
                    px_x,
                    max(p0[1], p1[1]),
                    s.thickness * scale,
                    s.kind,
                    s.dashed,
                    P_VEC_DEFAULT,
                    "vec",
                )
            )
    xs = tuple(
        _cluster_coords([s.coord for s in px_segs if s.orientation == "V"], snap_pt * scale, max_count=CV_MAX_COLS)
    )
    ys = tuple(
        _cluster_coords([s.coord for s in px_segs if s.orientation == "H"], snap_pt * scale, max_count=CV_MAX_ROWS)
    )
    return ChannelAResult("ok", tuple(px_segs), xs, ys, len(raw_list))


def vector_prob_grid(
    segments: Sequence[Segment],
    x_axes: Sequence[float],
    y_axes: Sequence[float],
) -> tuple[list[list[float]], list[list[float]]]:
    """Project normalized vector segments onto `(h_probs, v_probs)` axis grids."""
    n_rows, n_cols = len(y_axes) - 1, len(x_axes) - 1
    h_p = [[0.0] * n_cols for _ in range(n_rows + 1)]
    v_p = [[0.0] * (n_cols + 1) for _ in range(n_rows)]
    for s in segments:
        if s.orientation == "H":
            r = min(range(len(y_axes)), key=lambda i: abs(y_axes[i] - s.coord))
            for c in range(n_cols):
                if min(s.x1, x_axes[c + 1]) - max(s.x0, x_axes[c]) >= 0.45 * max(1.0, x_axes[c + 1] - x_axes[c]):
                    h_p[r][c] = max(h_p[r][c], s.prob)
        else:
            c = min(range(len(x_axes)), key=lambda i: abs(x_axes[i] - s.coord))
            for r in range(n_rows):
                if min(s.y1, y_axes[r + 1]) - max(s.y0, y_axes[r]) >= 0.45 * max(1.0, y_axes[r + 1] - y_axes[r]):
                    v_p[r][c] = max(v_p[r][c], s.prob)
    return h_p, v_p


__all__ = [
    "CHANNEL_A_JOIN_PT",
    "CHANNEL_A_MAX_SEGMENTS",
    "CHANNEL_A_MAX_THICKNESS_PT",
    "CHANNEL_A_MIN_ASPECT",
    "CHANNEL_A_MIN_OPACITY",
    "CHANNEL_A_SNAP_PT",
    "CV_MAX_COLS",
    "CV_MAX_ROWS",
    "ChannelAResult",
    "normalize_channel_a_segments",
    "vector_prob_grid",
]
