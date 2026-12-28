"""Page orientation arbitration, quadrant scoring, and TransformDag construction."""

from __future__ import annotations

import logging
import math

from adapters.ocr.engines import worker
from adapters.ocr.geometry.affine import turn
from adapters.ocr.geometry.color import run_branch_a, run_branch_b
from adapters.ocr.geometry.config import OrientationProbePolicy
from adapters.ocr.geometry.dag import Affine2D, TransformDag, TransformNode
from adapters.ocr.geometry.remap import fused_remap_single_pass
from adapters.ocr.geometry.skew import arbitrate_quadrant, estimate_skew, glyph_nn_anisotropy_probs

ANGLES = (0, 90, 180, 270)
_DEFAULT_ORIENTATION_PROBE_POLICY = OrientationProbePolicy()
_LOG = logging.getLogger(__name__)


def clockwise(size, angle):
    w, h = size
    return {
        0: (1, 0, 0, 1, 0, 0),
        90: (0, 1, -1, 0, h, 0),
        180: (-1, 0, 0, -1, w, h),
        270: (0, -1, 1, 0, 0, w),
    }[angle]


def score(words, horizontal):
    mass = total = 0
    for word in words:
        (x, y), _, (r, b), _ = word["quad"]
        n = sum(c.isalnum() for c in word["text"])
        if n >= 2 and (not horizontal or r - x > b - y):
            mass += n
            total += n * word["confidence"]
    return round(total / mass, 3) if mass >= (30 if horizontal else 6) else 0


def decide(scores):
    first, second = sorted(scores, key=scores.get, reverse=True)[:2]
    if scores[first] >= 75 and scores[first] - scores[second] >= 10:
        return first
    return None


def _horizontal_mass(words):
    mass = 0
    for word in words:
        (x, y), _, (r, b), _ = word["quad"]
        n = sum(c.isalnum() for c in word["text"])
        if n >= 2 and r - x > b - y:
            mass += n
    return mass


def _probe_vertical_orientation(deskewed, *, policy: OrientationProbePolicy = _DEFAULT_ORIENTATION_PROBE_POLICY):
    """Preview probe across (0, 90, 270) weighted by confidence and alphanumeric mass."""
    from PIL import Image

    scale = min(1.0, float(policy.preview_max_dim) / max(1, max(deskewed.size)))
    if scale < 1.0:
        preview = deskewed.resize(
            (max(1, int(deskewed.width * scale)), max(1, int(deskewed.height * scale))),
            Image.Resampling.BILINEAR,
        )
    else:
        preview = deskewed
    raw_conf = {0: 0.0, 90: 0.0, 180: 0.0, 270: 0.0}
    qualities = {0: 0.0, 90: 0.0, 180: 0.0, 270: 0.0}
    masses = {0: 0, 90: 0, 180: 0, 270: 0}
    for angle in (0, 90, 270):
        cand = preview if angle == 0 else preview.rotate(-angle, expand=True, fillcolor=255)
        try:
            words = worker.tesseract(cand, policy.preview_dpi, psm=6)
        except Exception:
            return None
        conf = float(score(words, horizontal=True))
        mass = _horizontal_mass(words)
        masses[angle] = mass
        raw_conf[angle] = conf
        qualities[angle] = conf * math.log1p(max(0, mass))
    if max(raw_conf.values()) < 20.0:
        cand180 = preview.rotate(-180, expand=True, fillcolor=255)
        try:
            words180 = worker.tesseract(cand180, policy.preview_dpi, psm=6)
            c180 = float(score(words180, horizontal=True))
            m180 = _horizontal_mass(words180)
            masses[180] = m180
            raw_conf[180] = c180
            qualities[180] = c180 * math.log1p(max(0, m180))
        except Exception as exc:
            _LOG.debug("orientation_180_probe_failed: %s", exc)
    ranked = sorted(ANGLES, key=lambda a: qualities[a], reverse=True)
    best_a, second_a = ranked[0], ranked[1]
    best_q, second_q = qualities[best_a], qualities[second_a]
    if max(masses.values()) <= 12 and qualities[90] <= qualities[0] * 1.6 and qualities[270] <= qualities[0] * 1.6:
        return (0.76, 0.08, 0.08, 0.08)
    if best_q <= 0.0:
        return None
    if raw_conf[90] < 25.0 and raw_conf[270] < 25.0 and (raw_conf[0] >= 25.0 or best_q < max(1e-6, 1.6 * second_q)):
        return (0.72, 0.09, 0.10, 0.09)
    if raw_conf[best_a] >= 25.0 and best_q >= max(1e-6, 1.6 * second_q):
        temp = max(18.0, 0.22 * best_q)
        exps = [math.exp((qualities[a] - best_q) / temp) for a in ANGLES]
        denom = sum(exps) or 1.0
        return tuple(v / denom for v in exps)
    total = sum(qualities.values()) or 1.0
    return tuple(qualities[a] / total for a in ANGLES)


def _orient_rgb_two_branch(
    rgb_image,
    *,
    pdf_rotate_hint_cw=0,
    four_view_probs=None,
    volume_consensus_cw=None,
    allow_orientation_probe=True,
):
    """Preserve RGB color for Branch A seal detection, deskew first, then arbitrate quadrant."""
    branch_a = run_branch_a(rgb_image)
    branch_b = run_branch_b(rgb_image, branch_a)
    skew_est = estimate_skew(branch_b.ocr_gray)
    deskew_m = turn(-skew_est.angle_deg, rgb_image.size, rgb_image.size) if skew_est.angle_deg else (1, 0, 0, 1, 0, 0)
    deskewed = (
        fused_remap_single_pass(branch_b.ocr_gray, Affine2D(deskew_m), rgb_image.size, fill=255)
        if skew_est.angle_deg
        else branch_b.ocr_gray
    )
    aniso = glyph_nn_anisotropy_probs(deskewed)
    if four_view_probs is not None:
        model_probs = four_view_probs
    elif volume_consensus_cw in ANGLES and aniso[1] > aniso[0] * 0.90:
        probs = [0.06, 0.06, 0.06, 0.06]
        probs[ANGLES.index(volume_consensus_cw)] = 0.82
        model_probs = tuple(probs)
    elif allow_orientation_probe and (aniso[1] > aniso[0] * 0.90 or volume_consensus_cw in (90, 270)):
        probed = _probe_vertical_orientation(deskewed)
        model_probs = probed if probed is not None else (0.12, 0.38, 0.12, 0.38)
    elif pdf_rotate_hint_cw == 0 and abs(aniso[0] - aniso[1]) <= 0.08:
        model_probs = (0.72, 0.09, 0.10, 0.09)
    else:
        model_probs = (0.62, 0.12, 0.14, 0.12)
    quad = arbitrate_quadrant(
        model_probs,
        aniso,
        pdf_rotate_hint_cw=pdf_rotate_hint_cw,
        volume_consensus_cw=volume_consensus_cw,
    )
    return branch_a, branch_b, skew_est, deskewed, deskew_m, quad


def build_page_transform_dag(
    *,
    page,
    crop,
    user_unit,
    rotate,
    dpi,
    out_size,
    branch_a,
    branch_b,
    skew_est,
    quad,
    turn_cw,
    q_eff,
    matrix,
    fused_m,
    width_pt,
    height_pt,
):
    dag = TransformDag(
        page=page,
        region="page",
        renderer=worker.BINARY,
        raw_crop=[round(v * 1e6) for v in crop],
        crop=[round(v * 1e6) for v in crop],
        user_unit=round(user_unit * 1e6),
        rotate=int(rotate) % 360,
        dpi=dpi,
        buffer_px=list(out_size),
        branch_a=branch_a.to_summary_dict(),
        branch_b=branch_b.to_summary_dict(),
        orientation={
            "skew_deg": skew_est.angle_deg,
            "skew_method": skew_est.method,
            "quadrant_cw": turn_cw,
            "margin_delta_p": quad.margin_delta_p,
            "ambiguous": quad.ambiguous,
            "volume_consensus_applied": quad.volume_consensus_applied,
        },
    )
    dag.add_node(
        TransformNode(
            id="n_render",
            parent=None,
            depth=0,
            source="pdf_pt",
            target="page_px",
            level="page_root",
            kind="affine",
            op="render",
            provenance="CropBox intersect MediaBox, nominal DPI",
            affine_fwd=Affine2D(matrix),
        )
    )
    dag.add_node(
        TransformNode(
            id="n_deskew_quad",
            parent="n_render",
            depth=1,
            source="page_px",
            target="upright_px",
            level="page_root",
            kind="affine",
            op="so2_deskew_and_quadrant",
            provenance=f"{skew_est.method} skew={skew_est.angle_deg} cw={q_eff}",
            affine_fwd=Affine2D(fused_m),
        )
    )
    return dag.to_dict(width_pt, height_pt)


__all__ = [
    "ANGLES",
    "_horizontal_mass",
    "_orient_rgb_two_branch",
    "_probe_vertical_orientation",
    "build_page_transform_dag",
    "clockwise",
    "decide",
    "score",
]
