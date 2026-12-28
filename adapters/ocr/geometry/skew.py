"""`SO(2)` Step 1 full-range deskew `(-45°, +45°]` and Step 2 4-signal quadrant arbitration."""

from __future__ import annotations

import math
from dataclasses import dataclass

from PIL import Image

from adapters.ocr.geometry.config import SkewPolicy
from adapters.ocr.geometry.remap import box_area_downscale

SKEW_DEAD_ZONE_DEG = 0.15
SKEW_AGREEMENT_DEG = 0.8
SKEW_PEAK_RATIO_MIN = 2.0
SKEW_MIN_INLIERS = 10
ORIENTATION_MARGIN_MIN = 0.35
ORIENTATION_VOLUME_LOCK = 0.60
GAP_ORIENTATION_AMBIGUOUS = "orientation_ambiguous"
QUADRANTS = (0, 90, 180, 270)


@dataclass(frozen=True)
class SkewEstimate:
    angle_deg: float
    method: str
    n_inliers: int
    peak_ratio: float
    agreement_ok: bool


@dataclass(frozen=True)
class QuadrantDecision:
    quadrant_cw: int | None
    probabilities: tuple[float, float, float, float]
    margin_delta_p: float
    ambiguous: bool
    volume_consensus_applied: bool
    gap: str | None


def fold_to_pm45(deg: float) -> float:
    a = deg % 90.0
    return a - 90.0 if a > 45.0 else a


def _projection_energy(gray: Image.Image, angle_deg: float) -> float:
    rot = gray.rotate(angle_deg, resample=Image.Resampling.BILINEAR, fillcolor=255)
    proj = rot.resize((1, rot.height), Image.Resampling.BOX).tobytes()
    return sum((255 - x) * (255 - x) for x in proj)


def _gradient_ortho_skew(small: Image.Image) -> tuple[float, int, float]:
    """Orthogonal weighted gradient orientation histogram over `[0, 180)` at `0.1°` bins."""
    w, h = small.size
    if w < 16 or h < 16:
        return 0.0, 0, 1.0
    data = small.tobytes()
    bins = 1800
    hist = [0.0] * bins
    inliers = 0
    for y in range(1, h - 1, 2):
        row_u = (y - 1) * w
        row_m = y * w
        row_d = (y + 1) * w
        for x in range(1, w - 1, 2):
            gx = (
                data[row_u + x + 1]
                + 2 * data[row_m + x + 1]
                + data[row_d + x + 1]
                - data[row_u + x - 1]
                - 2 * data[row_m + x - 1]
                - data[row_d + x - 1]
            )
            gy = (
                data[row_d + x - 1]
                + 2 * data[row_d + x]
                + data[row_d + x + 1]
                - data[row_u + x - 1]
                - 2 * data[row_u + x]
                - data[row_u + x + 1]
            )
            mag = math.hypot(gx, gy) * 0.25
            if mag < 24.0:
                continue
            inliers += 1
            deg = math.degrees(math.atan2(-gx, gy)) % 180.0
            hist[int(round(deg * 10.0)) % bins] += mag
    if inliers < SKEW_MIN_INLIERS:
        return 0.0, inliers, 1.0
    # Smooth with sigma ~ 0.4° (4 bins) and fold orthogonally with bonus beta = 2.0.
    half = bins // 2
    smooth = [0.0] * bins
    for i in range(bins):
        s = 0.0
        for d in range(-4, 5):
            s += hist[(i + d) % bins] * math.exp(-(d * d) / 32.0)
        smooth[i] = s
    scores = [smooth[i] + smooth[i + half] + 2.0 * min(smooth[i], smooth[i + half]) for i in range(half)]
    best_i = max(range(half), key=lambda k: scores[k])
    best_v = scores[best_i]
    med = sorted(scores)[half // 2] or 1e-9
    return best_i * 0.1, inliers, best_v / med


def _dual_projection_energy(gray: Image.Image, angle_deg: float) -> float:
    rot = gray.rotate(angle_deg, resample=Image.Resampling.BILINEAR, fillcolor=255)
    proj_h = rot.resize((1, rot.height), Image.Resampling.BOX).tobytes()
    proj_v = rot.resize((rot.width, 1), Image.Resampling.BOX).tobytes()
    return sum((255 - x) * (255 - x) for x in proj_h) + sum((255 - x) * (255 - x) for x in proj_v)


_DEFAULT_SKEW_POLICY = SkewPolicy()


def estimate_skew(image: Image.Image, *, policy: SkewPolicy = _DEFAULT_SKEW_POLICY) -> SkewEstimate:
    """Estimate full-range deskew angle in `(-45°, +45°]` without the legacy `±2.5°` ceiling."""
    gray = image.convert("L")
    small = box_area_downscale(gray, max_dim=640)
    ang_g, n_inliers, ratio_g = _gradient_ortho_skew(small)
    if n_inliers >= SKEW_MIN_INLIERS and ratio_g >= SKEW_PEAK_RATIO_MIN:
        # Dual-axis projection refinement around gradient angle locks subtle 0.5-1.5° skew tightly.
        coarse = fold_to_pm45(ang_g)
        cand = max(
            ((_dual_projection_energy(small, coarse + d * 0.1), coarse + d * 0.1) for d in range(-20, 21)),
            key=lambda item: item[0],
        )
        base_e = _dual_projection_energy(small, 0.0)
        cand_e = cand[0]
        if cand_e > base_e * 1.02 or abs(coarse) >= SKEW_DEAD_ZONE_DEG:
            chosen = fold_to_pm45(cand[1] if cand_e >= _dual_projection_energy(small, coarse) else coarse)
            # Reject extreme skew (> 12 deg) or unverified angles on sparse pages.
            if (
                abs(chosen) > policy.extreme_angle_deg
                and (n_inliers < policy.extreme_min_inliers or cand_e < base_e * policy.extreme_min_proj_gain)
                or n_inliers < policy.sparse_inliers_max
                and abs(chosen) > policy.sparse_max_angle_deg
                and cand_e < base_e * policy.sparse_min_proj_gain
            ):
                final = 0.0
            else:
                final = 0.0 if abs(chosen) < SKEW_DEAD_ZONE_DEG else chosen
            return SkewEstimate(
                angle_deg=round(final, 3),
                method="grad_ortho_h180",
                n_inliers=n_inliers,
                peak_ratio=ratio_g,
                agreement_ok=True,
            )
    # Projection sweep fallback across full (-45°, +45°].
    thumb = box_area_downscale(gray, max_dim=220)
    coarse_e, coarse_a = max((_projection_energy(thumb, float(a)), float(a)) for a in range(-44, 46, 2))
    fine_e, fine_a = max((_projection_energy(thumb, coarse_a + d * 0.25), coarse_a + d * 0.25) for d in range(-8, 9))
    base_e = max(1.0, _projection_energy(thumb, 0.0))
    ratio = max(coarse_e, fine_e) / base_e
    folded = fold_to_pm45(fine_a)
    final = 0.0 if (ratio < 1.05 or abs(folded) < SKEW_DEAD_ZONE_DEG) else folded
    return SkewEstimate(
        angle_deg=round(final, 3),
        method="projection_full_range_fallback",
        n_inliers=n_inliers,
        peak_ratio=ratio,
        agreement_ok=True,
    )


def _norm4(vals: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    clamped = tuple(max(0.0, float(v)) for v in vals)
    total = sum(clamped)
    if total <= 1e-12:
        return (0.25, 0.25, 0.25, 0.25)
    return tuple(v / total for v in clamped)  # type: ignore[return-value]


def _top_margin(probs: tuple[float, float, float, float]) -> tuple[int, float]:
    order = sorted(range(4), key=lambda i: probs[i], reverse=True)
    return order[0], probs[order[0]] - probs[order[1]]


def _flood_glyph_box(
    data: bytes,
    visited: bytearray,
    w: int,
    h: int,
    sx: int,
    sy: int,
) -> tuple[int, int, int, int, int]:
    visited[sy * w + sx] = 1
    stack = [(sx, sy)]
    min_x = max_x = sx
    min_y = max_y = sy
    cnt = 0
    while stack:
        cx, cy = stack.pop()
        cnt += 1
        min_x = cx if cx < min_x else min_x
        max_x = cx if cx > max_x else max_x
        min_y = cy if cy < min_y else min_y
        max_y = cy if cy > max_y else max_y
        if cnt > 2048:
            continue
        for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
            if 0 <= nx < w and 0 <= ny < h:
                ni = ny * w + nx
                if not visited[ni] and data[ni] < 180:
                    visited[ni] = 1
                    stack.append((nx, ny))
    return min_x, min_y, max_x, max_y, cnt


def _sample_band_centroids(
    data: bytes,
    visited: bytearray,
    w: int,
    h: int,
    by0: int,
    by1: int,
    *,
    per_band_cap: int,
    remaining_cap: int,
) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    limit = min(per_band_cap, remaining_cap)
    for y in range(by0, by1):
        row = y * w
        for x in range(w):
            if visited[row + x] or data[row + x] >= 180:
                continue
            min_x, min_y, max_x, max_y, cnt = _flood_glyph_box(data, visited, w, h, x, y)
            bw, bh = max_x - min_x + 1, max_y - min_y + 1
            if 2 <= bw <= 48 and 2 <= bh <= 48 and bw * bh <= 1600 and cnt >= 4:
                out.append((0.5 * (min_x + max_x), 0.5 * (min_y + max_y)))
                if len(out) >= limit:
                    return out
    return out


def _tally_nn_directions(centroids: list[tuple[float, float]]) -> tuple[int, int]:
    horiz = vert = 0
    for i, (x0, y0) in enumerate(centroids):
        best_d2 = math.inf
        bdx = bdy = 0.0
        for j, (x1, y1) in enumerate(centroids):
            if i == j:
                continue
            dx, dy = x1 - x0, y1 - y0
            d2 = dx * dx + dy * dy
            if 4.0 < d2 < best_d2:
                best_d2, bdx, bdy = d2, abs(dx), abs(dy)
        if bdx > bdy * 1.15:
            horiz += 1
        elif bdy > bdx * 1.15:
            vert += 1
    return horiz, vert


def glyph_nn_anisotropy_probs(gray: Image.Image) -> tuple[float, float, float, float]:
    """Estimate horizontal vs vertical text-line anisotropy using 2..48 px connected components."""
    small = box_area_downscale(gray.convert("L"), max_dim=480)
    w, h = small.size
    data = small.tobytes()
    visited = bytearray(w * h)
    centroids: list[tuple[float, float]] = []
    y_start = int(h * 0.05)
    y_end = max(y_start + 1, int(h * 0.95))
    bands = 6
    band_h = max(1, (y_end - y_start + bands - 1) // bands)
    for b_idx in range(bands):
        by0 = y_start + b_idx * band_h
        by1 = min(y_end, by0 + band_h)
        if by0 >= by1 or len(centroids) >= 384:
            break
        centroids.extend(
            _sample_band_centroids(data, visited, w, h, by0, by1, per_band_cap=64, remaining_cap=384 - len(centroids))
        )
    if len(centroids) < 4:
        return (0.25, 0.25, 0.25, 0.25)
    horiz, vert = _tally_nn_directions(centroids)
    total = max(1, horiz + vert)
    ph = 0.5 * (horiz / total)
    pv = 0.5 * (vert / total)
    return (ph, pv, ph, pv)


def arbitrate_quadrant(
    four_view_probs: tuple[float, float, float, float],
    anisotropy_probs: tuple[float, float, float, float],
    *,
    pdf_rotate_hint_cw: int | None = None,
    volume_consensus_cw: int | None = None,
) -> QuadrantDecision:
    """4-signal quadrant arbitration strictly after deskew; fail-closed on `ΔP < 0.35`."""
    model = _norm4(four_view_probs)
    m_best, m_margin = _top_margin(model)
    combined = [0.80 * model[i] + 0.20 * max(0.0, anisotropy_probs[i]) for i in range(4)]
    vol_applied = False
    if m_margin < ORIENTATION_VOLUME_LOCK:
        if pdf_rotate_hint_cw is not None and (pdf_rotate_hint_cw % 360) in QUADRANTS:
            combined[QUADRANTS.index(pdf_rotate_hint_cw % 360)] += 0.05
        if volume_consensus_cw is not None and (volume_consensus_cw % 360) in QUADRANTS:
            combined[QUADRANTS.index(volume_consensus_cw % 360)] += 0.12
            vol_applied = True
    norm = _norm4((combined[0], combined[1], combined[2], combined[3]))
    best_i, margin = _top_margin(norm)
    eff_i = m_best if m_margin >= ORIENTATION_VOLUME_LOCK else best_i
    eff_m = m_margin if m_margin >= ORIENTATION_VOLUME_LOCK else margin
    if eff_m < ORIENTATION_MARGIN_MIN:
        return QuadrantDecision(
            quadrant_cw=None,
            probabilities=norm,
            margin_delta_p=eff_m,
            ambiguous=True,
            volume_consensus_applied=vol_applied,
            gap=GAP_ORIENTATION_AMBIGUOUS,
        )
    return QuadrantDecision(
        quadrant_cw=QUADRANTS[eff_i],
        probabilities=norm,
        margin_delta_p=eff_m,
        ambiguous=False,
        volume_consensus_applied=vol_applied,
        gap=None,
    )


def classify_header_axis_cw(
    crop: Image.Image,
    *,
    vertical_prior_cw: int = 270,
    textline_flip_180: bool = False,
) -> int:
    """3-level cell header orientation classifier with parameterized vertical prior (`90° CCW`)."""
    luma = crop.convert("L")
    w, h = max(1, luma.width), max(1, luma.height)
    data = luma.tobytes()
    row_proj = [0.0] * h
    col_proj = [0.0] * w
    for y in range(h):
        row = y * w
        for x in range(w):
            ink = 255 - data[row + x]
            row_proj[y] += ink
            col_proj[x] += ink

    def _var(vals: list[float]) -> float:
        if len(vals) <= 1:
            return 0.0
        mean = sum(vals) / len(vals)
        return sum((v - mean) ** 2 for v in vals) / len(vals)

    row_var = _var(row_proj) / (w * w)
    col_var = _var(col_proj) / (h * h)
    is_vert = (h / w >= 1.8 and col_var >= row_var * 0.85) or col_var > row_var * 1.6
    base = (vertical_prior_cw % 360) if is_vert else 0
    return (base + 180) % 360 if textline_flip_180 else base
