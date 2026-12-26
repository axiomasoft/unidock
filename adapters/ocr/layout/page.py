"""Two-branch RGB geometry, SO(2) deskew + 4-signal quadrant arbitration, Smart DPI/tiling, and single-pass OCR."""
import math
from pathlib import Path
import subprocess

from adapters.ocr.engines import worker
from adapters.ocr.geometry.color import run_branch_a, run_branch_b
from adapters.ocr.geometry.dag import Affine2D, TransformDag, TransformNode
from adapters.ocr.geometry.remap import fused_remap_single_pass
from adapters.ocr.geometry.skew import arbitrate_quadrant, estimate_skew, glyph_nn_anisotropy_probs
from adapters.ocr.layout.geometry import chain, device, inverse, pt, turn
from adapters.ocr.layout.tiling import (
    SINGLE_PASS_MAX_PIXELS,
    deduplicate_tile_words,
    plan_smart_dpi_and_tiling,
)
from adapters.ocr.layout.trust import text_layer_trustworthy

ROOT = Path(__file__).resolve().parents[3]
ANGLES = (0, 90, 180, 270)
VECTOR_OPERATORS = frozenset({"m", "l", "c", "v", "y", "re", "S", "s", "f", "f*", "B", "B*"})

STATUS_OK = "OK"
STATUS_NATIVE_ONLY = "NATIVE_ONLY"
STATUS_EMPTY_RENDER = "EMPTY_RENDER"
STATUS_RENDER_FAILED = "RENDER_FAILED"
STATUS_OCR_EMPTY = "OCR_EMPTY"


class RenderFailedError(RuntimeError):
    """PDF renderer worker failed to produce a page raster."""


def is_blank_image(image, *, threshold=245, min_dark_pixels=16):
    """True when the rendered image contains virtually no dark ink pixels."""
    luma = image if image.mode == "L" else image.convert("L")
    hist = luma.histogram()
    return sum(hist[:threshold]) < min_dark_pixels


def is_vector_drawing(meta, thumb=None):
    """Detect pages containing vector drawings even when accompanied by a short title."""
    ops = meta.get("operators")
    if isinstance(ops, dict):
        if ops.get("vector_only") is True or int(ops.get("vector_ops", 0)) >= 8:
            return True
    elif isinstance(ops, list) and ops:
        vec = sum(1 for op in ops if (op.get("op") if isinstance(op, dict) else op) in VECTOR_OPERATORS)
        if vec >= 8:
            return True
    annots = meta.get("annotations")
    if isinstance(annots, dict) and int(annots.get("with_appearance", 0)) > 0:
        return True
    if not ops and thumb is not None:
        visible = (meta.get("native", {}).get("visible") or "").strip()
        if len(visible) < 200:
            dark = sum(thumb.convert("L").histogram()[:245])
            if dark > max(600, len(visible) * 45):
                return True
    return False


def should_skip_ocr(meta, thumb=None):
    """Skip OCR only when all G0-G11 trust gates pass and no raster/vector drawing is present."""
    assessment = text_layer_trustworthy(
        meta,
        thumb=thumb,
        is_vector_drawing=is_vector_drawing(meta, thumb),
    )
    return assessment.trustworthy


def _render_page(path, page, dpi, *, tile=None, strip_annotations=False):
    try:
        return worker.rasterize(path, page, dpi, tile=tile, strip_annotations=strip_annotations)
    except (ValueError, RuntimeError, OSError, TimeoutError, subprocess.TimeoutExpired) as exc:
        raise RenderFailedError(str(exc)) from exc


def _render_memory_safe_fallback(path, page, width_pt, height_pt, user_unit, plan_dpi):
    """Fallback to a memory-safe capped single-pass DPI when large-page render OOMs."""
    area_pt2 = max(1.0, abs(width_pt) * abs(height_pt) * user_unit * user_unit)
    cap_dpi = max(120, min(plan_dpi, math.floor(72.0 * math.sqrt(SINGLE_PASS_MAX_PIXELS / area_pt2))))
    candidates = []
    for cand in (cap_dpi, 150, 120):
        if cand <= plan_dpi and cand not in candidates:
            candidates.append(cand)
    last_exc = None
    for eff_dpi in candidates:
        try:
            return _render_page(path, page, eff_dpi), eff_dpi
        except RenderFailedError as exc:
            last_exc = exc
    raise last_exc if last_exc is not None else RenderFailedError("memory_safe_render_failed")


def clockwise(size, angle):
    w, h = size
    return {0: (1, 0, 0, 1, 0, 0), 90: (0, 1, -1, 0, h, 0),
            180: (-1, 0, 0, -1, w, h), 270: (0, -1, 1, 0, 0, w)}[angle]


def score(words, horizontal):
    mass = total = 0
    for word in words:
        (x, y), _, (r, b), _ = word["quad"]
        n = sum(c.isalnum() for c in word["text"])
        if n >= 2 and (not horizontal or r-x > b-y):
            mass += n
            total += n * word["confidence"]
    return round(total / mass, 3) if mass >= (30 if horizontal else 6) else 0


def decide(scores):
    first, second = sorted(scores, key=scores.get, reverse=True)[:2]
    if scores[first] >= 75 and scores[first] - scores[second] >= 10:
        return first
    return None


def _ocr_tiled(path, page, plan, *, paragraphs=False):
    collected = []
    gutter = 2
    for tile_idx, (tx, ty, tw, th) in enumerate(plan.tiles):
        tile_rgb = _render_page(path, page, plan.dpi, tile=(tx, ty, tw, th))
        branch_a = run_branch_a(tile_rgb)
        branch_b = run_branch_b(tile_rgb, branch_a)
        tile_words = worker.tesseract(branch_b.ocr_gray, plan.dpi, psm=3, paragraphs=paragraphs)
        for word in tile_words:
            xs = [p[0] for p in word["quad"]]
            ys = [p[1] for p in word["quad"]]
            lx0, ly0, lx1, ly1 = min(xs), min(ys), max(xs), max(ys)
            # Exclude truncated words touching an interior overlapping tile boundary.
            if tx > 0 and lx0 < gutter:
                continue
            if tx + tw < plan.width_px and lx1 > tw - gutter:
                continue
            if ty > 0 and ly0 < gutter:
                continue
            if ty + th < plan.height_px and ly1 > th - gutter:
                continue
            shifted = dict(word)
            shifted["block"] = tile_idx * 1000 + int(word.get("block", 0))
            shifted["quad"] = [[u + tx, v + ty] for u, v in word["quad"]]
            collected.append(shifted)
    return deduplicate_tile_words(collected, iou_threshold=0.45)


def _horizontal_mass(words):
    mass = 0
    for word in words:
        (x, y), _, (r, b), _ = word["quad"]
        n = sum(c.isalnum() for c in word["text"])
        if n >= 2 and r - x > b - y:
            mass += n
    return mass


def _probe_vertical_orientation(deskewed):
    """Preview probe across (0, 90, 270) weighted by confidence and alphanumeric mass."""
    from PIL import Image

    scale = min(1.0, 1600.0 / max(1, max(deskewed.size)))
    if scale < 1.0:
        preview = deskewed.resize(
            (max(1, int(deskewed.width * scale)), max(1, int(deskewed.height * scale))),
            Image.Resampling.BILINEAR,
        )
    else:
        preview = deskewed
    raw_conf = {0: 0.0, 90: 0.0, 180: 0.0, 270: 0.0}
    qualities = {0: 0.0, 90: 0.0, 180: 0.0, 270: 0.0}
    for angle in (0, 90, 270):
        cand = preview if angle == 0 else preview.rotate(-angle, expand=True, fillcolor=255)
        try:
            words = worker.tesseract(cand, 150, psm=6)
        except Exception:
            return None
        conf = float(score(words, horizontal=True))
        mass = _horizontal_mass(words)
        raw_conf[angle] = conf
        qualities[angle] = conf * math.log1p(max(0, mass))
    if max(raw_conf.values()) < 20.0:
        cand180 = preview.rotate(-180, expand=True, fillcolor=255)
        try:
            words180 = worker.tesseract(cand180, 150, psm=6)
            c180 = float(score(words180, horizontal=True))
            raw_conf[180] = c180
            qualities[180] = c180 * math.log1p(max(0, _horizontal_mass(words180)))
        except Exception:
            pass
    ranked = sorted(ANGLES, key=lambda a: qualities[a], reverse=True)
    best_a, second_a = ranked[0], ranked[1]
    best_q, second_q = qualities[best_a], qualities[second_a]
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
    elif volume_consensus_cw in ANGLES and aniso[1] > aniso[0] * 1.15:
        probs = [0.06, 0.06, 0.06, 0.06]
        probs[ANGLES.index(volume_consensus_cw)] = 0.82
        model_probs = tuple(probs)
    elif allow_orientation_probe and aniso[1] > aniso[0] * 1.15:
        probed = _probe_vertical_orientation(deskewed)
        model_probs = probed if probed is not None else (0.12, 0.38, 0.12, 0.38)
    elif pdf_rotate_hint_cw == 0 and abs(aniso[0] - aniso[1]) <= 0.08:
        # Sparse or near-isotropic upright page with no strong vertical anisotropy signal.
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


def read(path, page, mode, preview=None):
    if preview is not None:
        meta, thumb = preview
        preview_dpi = 72
    else:
        preview_dpi = 150
        try:
            meta, thumb = worker.render(path, page, preview_dpi)
        except (ValueError, RuntimeError, OSError, TimeoutError, subprocess.TimeoutExpired) as exc:
            raise RenderFailedError(str(exc)) from exc
    prepared = mode != "ocr"
    g = meta["geometry"]
    crop = g["crop"]
    width_pt = max(1.0, abs(crop[2] - crop[0]))
    height_pt = max(1.0, abs(crop[3] - crop[1]))
    user_unit = float(g.get("unit", 1.0))
    plan = plan_smart_dpi_and_tiling(width_pt, height_pt, user_unit=user_unit)
    dpi = plan.dpi if prepared else preview_dpi
    memory_capped_dpi = None

    vec = is_vector_drawing(meta, thumb)
    trust = text_layer_trustworthy(meta, thumb=thumb, is_vector_drawing=vec)
    if trust.trustworthy:
        return dict(
            page=page,
            status=STATUS_NATIVE_ONLY,
            geometry=g,
            images=[],
            native=meta["native"],
            scores={},
            correction_cw=None,
            dpi=preview_dpi,
            inverse=None,
            words=[],
            trust=trust.to_dict(),
            suspicious_text_layer=False,
            tiling=plan.to_dict(),
        )
    if not meta["native"]["visible"] and is_blank_image(thumb):
        return dict(
            page=page,
            status=STATUS_EMPTY_RENDER,
            geometry=g,
            images=meta["raster"],
            native=meta["native"],
            scores={},
            correction_cw=None,
            dpi=preview_dpi,
            inverse=None,
            words=[],
            trust=trust.to_dict(),
            suspicious_text_layer=False,
            tiling=plan.to_dict(),
        )

    source_rgb = None
    if prepared and plan.mode == "tiled":
        try:
            words = _ocr_tiled(path, page, plan, paragraphs=preview is not None)
            _, matrix = device(g, dpi)
            back = inverse(matrix)
            for word in words:
                word["pdf_pt"] = [pt(back, p) for p in word["quad"]]
                worker.require(all(math.isfinite(v) for p in word["pdf_pt"] for v in p), "coordinate")
            status = STATUS_OK if any(w["text"].strip() for w in words) else STATUS_OCR_EMPTY
            return dict(
                page=page,
                status=status,
                geometry=g,
                images=meta["raster"],
                native=meta["native"],
                scores={},
                correction_cw=0,
                dpi=dpi,
                inverse=back,
                words=words,
                trust=trust.to_dict(),
                suspicious_text_layer=trust.suspicious_text_layer,
                tiling=plan.to_dict(),
            )
        except RenderFailedError:
            source_rgb, memory_capped_dpi = _render_memory_safe_fallback(
                path, page, width_pt, height_pt, user_unit, plan.dpi
            )
            dpi = memory_capped_dpi

    if source_rgb is None:
        if prepared:
            try:
                source_rgb = _render_page(path, page, dpi)
            except RenderFailedError:
                source_rgb, memory_capped_dpi = _render_memory_safe_fallback(
                    path, page, width_pt, height_pt, user_unit, dpi
                )
                dpi = memory_capped_dpi
        else:
            source_rgb = thumb

    # Renderer already applies PDF /Rotate; avoid double-counting it in arbitration.
    branch_a, branch_b, skew_est, deskewed, deskew_m, quad = _orient_rgb_two_branch(
        source_rgb,
        pdf_rotate_hint_cw=0,
        four_view_probs=meta.get("doc_ori_probs"),
        volume_consensus_cw=meta.get("volume_consensus_cw"),
        allow_orientation_probe=prepared,
    )
    turn_cw = quad.quadrant_cw
    q_eff = turn_cw or 0
    quad_m = clockwise(deskewed.size, q_eff)
    w, h = deskewed.size
    out_size = (h, w) if q_eff in (90, 270) else (w, h)
    # Single-pass fused Mitchell-Netravali remap (deskew + quadrant together).
    fused_m = chain(deskew_m, quad_m)
    rectified = (
        fused_remap_single_pass(branch_b.ocr_gray, Affine2D(fused_m), out_size, fill=255)
        if (skew_est.angle_deg or q_eff)
        else branch_b.ocr_gray
    )
    tiling_info = plan.to_dict()
    if memory_capped_dpi is not None:
        tiling_info["memory_capped_dpi"] = memory_capped_dpi

    if is_blank_image(rectified):
        return dict(
            page=page,
            status=STATUS_EMPTY_RENDER,
            geometry=g,
            images=meta["raster"],
            native=meta["native"],
            scores={a: round(p * 100.0, 3) for a, p in zip(ANGLES, quad.probabilities)},
            correction_cw=turn_cw,
            dpi=dpi,
            inverse=None,
            words=[],
            trust=trust.to_dict(),
            suspicious_text_layer=trust.suspicious_text_layer,
            tiling=tiling_info,
        )

    # Single OCR pass; on sparse pages where psm=3 drops isolated digits, compare psm=6.
    if mode == "paddle":
        words, _ = worker.paddle(rectified)
    elif prepared:
        words = worker.tesseract(rectified, dpi, psm=3, paragraphs=preview is not None)
        non_empty = sum(1 for w in words if w.get("text", "").strip())
        if non_empty < 15:
            alt_words = worker.tesseract(rectified, dpi, psm=6, paragraphs=preview is not None)
            def _wm(ws):
                return sum(max(0.0, float(w.get("confidence", 0.0))) * sum(c.isalnum() for c in w.get("text", "")) for w in ws)
            def _mc(ws):
                cs = [float(w.get("confidence", 0.0)) for w in ws if any(c.isalnum() for c in w.get("text", ""))]
                return (sum(cs) / len(cs)) if cs else 0.0
            mc_a, mc_b = _mc(words), _mc(alt_words)
            if _wm(alt_words) > _wm(words) * 1.15 and mc_b >= 60.0 and (not words or mc_b >= mc_a - 5.0):
                words = alt_words
    else:
        words = worker.tesseract(rectified, dpi, psm=6, paragraphs=preview is not None)

    _, matrix = device(g, dpi)
    page_inv = inverse(matrix)
    back = inverse(chain(matrix, fused_m))
    for word in words:
        word["pdf_pt"] = [pt(back, p) for p in word["quad"]]
        worker.require(all(math.isfinite(v) for p in word["pdf_pt"] for v in p), "coordinate")

    dag = TransformDag(
        page=page,
        region="page",
        renderer=worker.BINARY,
        raw_crop=[round(v * 1e6) for v in crop],
        crop=[round(v * 1e6) for v in crop],
        user_unit=round(user_unit * 1e6),
        rotate=int(g.get("rotate", 0)) % 360,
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
    dag_doc = dag.to_dict(width_pt, height_pt)
    status = STATUS_OK if any(w["text"].strip() for w in words) else STATUS_OCR_EMPTY
    return dict(
        page=page,
        status=status,
        geometry=g,
        images=meta["raster"],
        native=meta["native"],
        scores={a: round(p * 100.0, 3) for a, p in zip(ANGLES, quad.probabilities)},
        correction_cw=turn_cw,
        skew_deg=skew_est.angle_deg,
        orientation=dag_doc["orientation"],
        branch_a=branch_a.to_summary_dict(),
        branch_b=branch_b.to_summary_dict(),
        seal_candidates=branch_a.seal_candidates,
        transform_dag=dag_doc,
        dpi=dpi,
        inverse=back,
        page_inverse=page_inv,
        _rectified_img=rectified,
        words=words,
        trust=trust.to_dict(),
        suspicious_text_layer=trust.suspicious_text_layer,
        tiling=tiling_info,
    )
