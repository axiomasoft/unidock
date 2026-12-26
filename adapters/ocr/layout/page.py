"""Two-branch RGB geometry, SO(2) deskew + 4-signal quadrant arbitration, Smart DPI/tiling, and single-pass OCR."""
import math
from pathlib import Path
import subprocess

from adapters.ocr.engines import worker
from adapters.ocr.geometry.color import run_branch_a, run_branch_b
from adapters.ocr.geometry.dag import Affine2D
from adapters.ocr.geometry.remap import fused_remap_single_pass
from adapters.ocr.layout.geometry import chain, device, inverse, pt, turn
from adapters.ocr.layout.page_orient import (
    ANGLES,
    _horizontal_mass,
    _orient_rgb_two_branch,
    _probe_vertical_orientation,
    build_page_transform_dag,
    clockwise,
    decide,
    score,
)
from adapters.ocr.layout.tiling import (
    SINGLE_PASS_MAX_PIXELS,
    deduplicate_tile_words,
    plan_smart_dpi_and_tiling,
)
from adapters.ocr.layout.trust import text_layer_trustworthy

ROOT = Path(__file__).resolve().parents[3]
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
            page=page, status=STATUS_NATIVE_ONLY, geometry=g, images=[], native=meta["native"],
            scores={}, correction_cw=None, dpi=preview_dpi, inverse=None, words=[],
            trust=trust.to_dict(), suspicious_text_layer=False, tiling=plan.to_dict(),
        )
    if not meta["native"]["visible"] and is_blank_image(thumb):
        return dict(
            page=page, status=STATUS_EMPTY_RENDER, geometry=g, images=meta["raster"], native=meta["native"],
            scores={}, correction_cw=None, dpi=preview_dpi, inverse=None, words=[],
            trust=trust.to_dict(), suspicious_text_layer=False, tiling=plan.to_dict(),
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
                page=page, status=status, geometry=g, images=meta["raster"], native=meta["native"],
                scores={}, correction_cw=0, dpi=dpi, inverse=back, words=words,
                trust=trust.to_dict(), suspicious_text_layer=trust.suspicious_text_layer, tiling=plan.to_dict(),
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
    fused_m = chain(deskew_m, quad_m)
    retain_rgb = bool(meta.get("retain_rectified_rgb"))
    rectified = (
        fused_remap_single_pass(branch_b.ocr_gray, Affine2D(fused_m), out_size, fill=255)
        if (skew_est.angle_deg or q_eff)
        else branch_b.ocr_gray
    )
    rectified_rgb = (
        fused_remap_single_pass(source_rgb.convert("RGB"), Affine2D(fused_m), out_size, fill=(255, 255, 255))
        if retain_rgb and (skew_est.angle_deg or q_eff)
        else (source_rgb.convert("RGB") if retain_rgb else None)
    )
    tiling_info = plan.to_dict()
    if memory_capped_dpi is not None:
        tiling_info["memory_capped_dpi"] = memory_capped_dpi

    if is_blank_image(rectified):
        return dict(
            page=page, status=STATUS_EMPTY_RENDER, geometry=g, images=meta["raster"], native=meta["native"],
            scores={a: round(p * 100.0, 3) for a, p in zip(ANGLES, quad.probabilities)},
            correction_cw=turn_cw, dpi=dpi, inverse=None, words=[],
            trust=trust.to_dict(), suspicious_text_layer=trust.suspicious_text_layer, tiling=tiling_info,
        )

    if mode == "paddle":
        words, _ = worker.paddle(rectified)
    elif prepared:
        words = worker.tesseract(rectified, dpi, psm=3, paragraphs=preview is not None)
        non_empty = sum(1 for w in words if w.get("text", "").strip())
        if non_empty < 20:
            def _reliable_score(ws):
                rel = [
                    w for w in ws
                    if float(w.get("confidence", 0.0)) >= 55.0 and any(c.isalnum() for c in w.get("text", ""))
                ]
                mass = sum(float(w["confidence"]) * sum(c.isalnum() for c in w["text"]) for w in rel)
                mean_c = (sum(float(w["confidence"]) for w in rel) / len(rel)) if rel else 0.0
                return mass, mean_c, len(rel)

            best_mass, _best_mc, best_cnt = _reliable_score(words)
            alt6 = worker.tesseract(rectified, dpi, psm=6, paragraphs=preview is not None)
            mass6, mc6, cnt6 = _reliable_score(alt6)
            if mass6 > best_mass * 1.15 and mc6 >= 60.0:
                words = alt6
                best_mass, best_cnt = mass6, cnt6
            if best_cnt < 10:
                alt11 = worker.tesseract(rectified, dpi, psm=11, paragraphs=preview is not None)
                mass11, mc11, _cnt11 = _reliable_score(alt11)
                if mass11 > best_mass * 1.20 and mc11 >= 62.0:
                    words = alt11
        # Post-OCR 90°/270° re-probe for non-tabular rotated pages that passed initial anisotropy.
        if q_eff == 0 and sum(rectified.histogram()[:245]) >= 3000:
            h_mass = _horizontal_mass(words)
            h_conf = float(score(words, horizontal=True))
            if h_mass < 25 or (h_conf < 58.0 and meta.get("volume_consensus_cw") in (90, 270)):
                re_probs = _probe_vertical_orientation(deskewed)
                if re_probs is not None:
                    best_idx = max(range(4), key=lambda i: re_probs[i])
                    alt_q = ANGLES[best_idx]
                    if alt_q in (90, 270) and re_probs[best_idx] >= max(0.55, re_probs[0] * 1.8):
                        q_eff = alt_q
                        turn_cw = alt_q
                        quad_m = clockwise(deskewed.size, q_eff)
                        out_size = (h, w)
                        fused_m = chain(deskew_m, quad_m)
                        rectified = fused_remap_single_pass(branch_b.ocr_gray, Affine2D(fused_m), out_size, fill=255)
                        if retain_rgb:
                            rectified_rgb = fused_remap_single_pass(source_rgb.convert("RGB"), Affine2D(fused_m), out_size, fill=(255, 255, 255))
                        words = worker.tesseract(rectified, dpi, psm=3, paragraphs=preview is not None)
    else:
        words = worker.tesseract(rectified, dpi, psm=6, paragraphs=preview is not None)

    _, matrix = device(g, dpi)
    page_inv = inverse(matrix)
    back = inverse(chain(matrix, fused_m))
    for word in words:
        word["pdf_pt"] = [pt(back, p) for p in word["quad"]]
        worker.require(all(math.isfinite(v) for p in word["pdf_pt"] for v in p), "coordinate")

    dag_doc = build_page_transform_dag(
        page=page, crop=crop, user_unit=user_unit, rotate=g.get("rotate", 0),
        dpi=dpi, out_size=out_size, branch_a=branch_a, branch_b=branch_b,
        skew_est=skew_est, quad=quad, turn_cw=turn_cw, q_eff=q_eff,
        matrix=matrix, fused_m=fused_m, width_pt=width_pt, height_pt=height_pt,
    )
    status = STATUS_OK if any(w["text"].strip() for w in words) else STATUS_OCR_EMPTY
    return dict(
        page=page, status=status, geometry=g, images=meta["raster"], native=meta["native"],
        scores={a: round(p * 100.0, 3) for a, p in zip(ANGLES, quad.probabilities)},
        correction_cw=turn_cw, skew_deg=skew_est.angle_deg, orientation=dag_doc["orientation"],
        branch_a=branch_a.to_summary_dict(), branch_b=branch_b.to_summary_dict(),
        seal_candidates=branch_a.seal_candidates, transform_dag=dag_doc, dpi=dpi,
        inverse=back, page_inverse=page_inv, _rectified_img=rectified, _rectified_rgb=rectified_rgb,
        raw_size=source_rgb.size, rectified_size=out_size, fused_m=fused_m, words=words,
        trust=trust.to_dict(), suspicious_text_layer=trust.suspicious_text_layer, tiling=tiling_info,
    )


__all__ = [
    "ANGLES",
    "ROOT",
    "STATUS_EMPTY_RENDER",
    "STATUS_NATIVE_ONLY",
    "STATUS_OCR_EMPTY",
    "STATUS_OK",
    "STATUS_RENDER_FAILED",
    "VECTOR_OPERATORS",
    "RenderFailedError",
    "_horizontal_mass",
    "_orient_rgb_two_branch",
    "_probe_vertical_orientation",
    "chain",
    "clockwise",
    "decide",
    "device",
    "inverse",
    "is_blank_image",
    "is_vector_drawing",
    "pt",
    "read",
    "score",
    "should_skip_ocr",
    "turn",
    "worker",
]
