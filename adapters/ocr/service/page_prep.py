"""Single-pass two-branch RGB geometry, SO(2) deskew + quadrant arbitration, Smart DPI/tiling, and OCR."""

from __future__ import annotations

import math
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.ocr.engines import worker
from adapters.ocr.geometry.affine import chain, device, inverse, pt, turn
from adapters.ocr.geometry.color import run_branch_a, run_branch_b
from adapters.ocr.geometry.dag import Affine2D
from adapters.ocr.geometry.page_orient import (
    ANGLES,
    _horizontal_mass,
    _orient_rgb_two_branch,
    _probe_vertical_orientation,
    build_page_transform_dag,
    clockwise,
    decide,
    score,
)
from adapters.ocr.geometry.preview_scale import plan_preview
from adapters.ocr.geometry.remap import fused_remap_single_pass
from adapters.ocr.geometry.tiling import (
    SINGLE_PASS_MAX_PIXELS,
    deduplicate_tile_words,
    stitch_tiled_lines,
)
from adapters.ocr.verification.text_trust import text_layer_trustworthy

ROOT = Path(__file__).resolve().parents[3]
VECTOR_OPERATORS = frozenset({"m", "l", "c", "v", "y", "re", "S", "s", "f", "f*", "B", "B*"})

STATUS_OK, STATUS_NATIVE_ONLY, STATUS_EMPTY_RENDER = "OK", "NATIVE_ONLY", "EMPTY_RENDER"
STATUS_RENDER_FAILED, STATUS_OCR_EMPTY = "RENDER_FAILED", "OCR_EMPTY"


class RenderFailedError(RuntimeError):
    """PDF renderer worker failed to produce a page raster."""


@dataclass
class PreparedPage:
    """Single-pass prepared raster and geometric metadata shared across OCR profiles on one page."""

    page: int
    meta: dict[str, Any]
    geometry: dict[str, Any]
    crop: Any
    width_pt: float
    height_pt: float
    user_unit: float
    dpi: int
    source_rgb: Any
    branch_a: Any
    branch_b: Any
    skew_est: Any
    deskewed: Any
    deskew_m: tuple[float, float, float, float, float, float]
    quad: Any
    turn_cw: int | None
    q_eff: int
    out_size: tuple[int, int]
    fused_m: tuple[float, float, float, float, float, float]
    rectified: Any
    rectified_rgb: Any
    retain_rgb: bool
    trust: Any
    tiling_info: dict[str, Any]
    is_vector: bool = False


def is_blank_image(image, *, threshold=245, min_dark_pixels=16) -> bool:
    """True when the rendered image contains virtually no dark ink pixels."""
    luma = image if image.mode == "L" else image.convert("L")
    return sum(luma.histogram()[:threshold]) < min_dark_pixels


def is_vector_drawing(meta, thumb=None) -> bool:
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
        if len(visible) < 200 and sum(thumb.convert("L").histogram()[:245]) > max(600, len(visible) * 45):
            return True
    return False


def should_skip_ocr(meta, thumb=None) -> bool:
    """Skip OCR only when all G0-G11 trust gates pass and no raster/vector drawing is present."""
    return text_layer_trustworthy(meta, thumb=thumb, is_vector_drawing=is_vector_drawing(meta, thumb)).trustworthy


def _render_page(path, page, dpi, *, tile=None, strip_annotations=False):
    try:
        return worker.rasterize(path, page, dpi, tile=tile, strip_annotations=strip_annotations)
    except (ValueError, RuntimeError, OSError, TimeoutError, subprocess.TimeoutExpired) as exc:
        raise RenderFailedError(str(exc)) from exc


def _render_memory_safe_fallback(path, page, width_pt, height_pt, user_unit, plan_dpi):
    """Fallback to a memory-safe capped single-pass DPI when large-page render OOMs."""
    area_pt2 = max(1.0, abs(width_pt) * abs(height_pt) * user_unit * user_unit)
    cap_dpi = max(120, min(plan_dpi, math.floor(72.0 * math.sqrt(SINGLE_PASS_MAX_PIXELS / area_pt2))))
    candidates = list(dict.fromkeys(c for c in (cap_dpi, 150, 120) if c <= plan_dpi))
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
            xs, ys = [p[0] for p in word["quad"]], [p[1] for p in word["quad"]]
            lx0, ly0, lx1, ly1 = min(xs), min(ys), max(xs), max(ys)
            if (tx > 0 and lx0 < gutter) or (tx + tw < plan.width_px and lx1 > tw - gutter):
                continue
            if (ty > 0 and ly0 < gutter) or (ty + th < plan.height_px and ly1 > th - gutter):
                continue
            shifted = dict(word)
            shifted["block"] = tile_idx * 1000 + int(word.get("block", 0))
            shifted["quad"] = [[u + tx, v + ty] for u, v in word["quad"]]
            collected.append(shifted)
    return stitch_tiled_lines(deduplicate_tile_words(collected, iou_threshold=0.45))


def _reliable_ocr_score(ws: list[dict[str, Any]]) -> tuple[float, float, int]:
    rel = [w for w in ws if float(w.get("confidence", 0.0)) >= 55.0 and any(c.isalnum() for c in w.get("text", ""))]
    mass = sum(float(w["confidence"]) * sum(c.isalnum() for c in w["text"]) for w in rel)
    mean_c = (sum(float(w["confidence"]) for w in rel) / len(rel)) if rel else 0.0
    return mass, mean_c, len(rel)


def _run_prepared_ocr_with_reprobe(prep: PreparedPage, *, paragraphs: bool) -> list[dict[str, Any]]:
    words = worker.tesseract(prep.rectified, prep.dpi, psm=3, paragraphs=paragraphs)
    if sum(1 for w in words if w.get("text", "").strip()) < 20:
        best_mass, _mc, best_cnt = _reliable_ocr_score(words)
        alt6 = worker.tesseract(prep.rectified, prep.dpi, psm=6, paragraphs=paragraphs)
        mass6, mc6, cnt6 = _reliable_ocr_score(alt6)
        if mass6 > best_mass * 1.15 and mc6 >= 60.0:
            words, best_mass, best_cnt = alt6, mass6, cnt6
        if best_cnt < 10:
            alt11 = worker.tesseract(prep.rectified, prep.dpi, psm=11, paragraphs=paragraphs)
            mass11, mc11, _cnt11 = _reliable_ocr_score(alt11)
            if mass11 > best_mass * 1.20 and mc11 >= 62.0:
                words = alt11
    if prep.q_eff == 0 and sum(prep.rectified.histogram()[:245]) >= 3000:
        h_mass = _horizontal_mass(words)
        h_conf = float(score(words, horizontal=True))
        if h_mass < 25 or (h_conf < 58.0 and prep.meta.get("volume_consensus_cw") in (90, 270)):
            re_probs = _probe_vertical_orientation(prep.deskewed)
            if re_probs is not None:
                best_idx = max(range(4), key=lambda i: re_probs[i])
                alt_q = ANGLES[best_idx]
                if alt_q in (90, 270) and re_probs[best_idx] >= max(0.55, re_probs[0] * 1.8):
                    w, h = prep.deskewed.size
                    prep.q_eff = prep.turn_cw = alt_q
                    prep.out_size = (h, w)
                    prep.fused_m = chain(prep.deskew_m, clockwise(prep.deskewed.size, alt_q))
                    prep.rectified = fused_remap_single_pass(
                        prep.branch_b.ocr_gray, Affine2D(prep.fused_m), prep.out_size, fill=255
                    )
                    if prep.retain_rgb:
                        prep.rectified_rgb = fused_remap_single_pass(
                            prep.source_rgb.convert("RGB"), Affine2D(prep.fused_m), prep.out_size, fill=(255, 255, 255)
                        )
                    words = worker.tesseract(prep.rectified, prep.dpi, psm=3, paragraphs=paragraphs)
    return words


def _acquire_source_raster(
    path,
    page: int,
    prepared: bool,
    plan: Any,
    g: dict[str, Any],
    meta: dict[str, Any],
    thumb: Any,
    trust: Any,
    *,
    width_pt: float,
    height_pt: float,
    user_unit: float,
    dpi: int,
    paragraphs: bool,
) -> tuple[Any, int, int | None, dict[str, Any] | None]:
    memory_capped_dpi = None
    if prepared and plan.mode == "tiled":
        try:
            words = _ocr_tiled(path, page, plan, paragraphs=paragraphs)
            _, matrix = device(g, dpi)
            back = inverse(matrix)
            for word in words:
                word["pdf_pt"] = [pt(back, p) for p in word["quad"]]
                worker.require(all(math.isfinite(v) for p in word["pdf_pt"] for v in p), "coordinate")
            tiled_doc = dict(
                page=page,
                status=STATUS_OK if any(w["text"].strip() for w in words) else STATUS_OCR_EMPTY,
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
            return None, dpi, None, tiled_doc
        except RenderFailedError:
            source_rgb, memory_capped_dpi = _render_memory_safe_fallback(
                path, page, width_pt, height_pt, user_unit, plan.dpi
            )
            return source_rgb, memory_capped_dpi, memory_capped_dpi, None
    if not prepared:
        return thumb, dpi, None, None
    try:
        return _render_page(path, page, dpi), dpi, None, None
    except RenderFailedError:
        source_rgb, memory_capped_dpi = _render_memory_safe_fallback(path, page, width_pt, height_pt, user_unit, dpi)
        return source_rgb, memory_capped_dpi, memory_capped_dpi, None


def prepare_page_raster(
    path,
    page: int,
    mode: str,
    preview=None,
) -> tuple[PreparedPage | None, dict[str, Any] | None]:
    """Run trust gate, render, Branch A/B, SO(2) deskew, and single-pass rectification once."""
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
    width_pt, height_pt = max(1.0, abs(crop[2] - crop[0])), max(1.0, abs(crop[3] - crop[1]))
    user_unit = float(g.get("unit", 1.0))
    plan = plan_preview(mode, meta, thumb, preview_dpi, width_pt, height_pt, user_unit)
    vec_flag = is_vector_drawing(meta, thumb)
    trust = text_layer_trustworthy(meta, thumb=thumb, is_vector_drawing=vec_flag)
    if trust.trustworthy:
        return None, dict(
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
        return None, dict(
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

    source_rgb, dpi, memory_capped_dpi, tiled_doc = _acquire_source_raster(
        path,
        page,
        prepared,
        plan,
        g,
        meta,
        thumb,
        trust,
        width_pt=width_pt,
        height_pt=height_pt,
        user_unit=user_unit,
        dpi=plan.dpi if prepared else preview_dpi,
        paragraphs=preview is not None,
    )
    if tiled_doc is not None:
        return None, tiled_doc

    branch_a, branch_b, skew_est, deskewed, deskew_m, quad = _orient_rgb_two_branch(
        source_rgb,
        pdf_rotate_hint_cw=0,
        four_view_probs=meta.get("doc_ori_probs"),
        volume_consensus_cw=meta.get("volume_consensus_cw"),
        allow_orientation_probe=prepared,
    )
    turn_cw = quad.quadrant_cw
    q_eff = turn_cw or 0
    w, h = deskewed.size
    out_size = (h, w) if q_eff in (90, 270) else (w, h)
    fused_m = chain(deskew_m, clockwise(deskewed.size, q_eff))
    retain_rgb = bool(meta.get("retain_rectified_rgb"))
    rectified = fused_remap_single_pass(branch_b.ocr_gray, Affine2D(fused_m), out_size, fill=255) if q_eff else deskewed
    rectified_rgb = (
        fused_remap_single_pass(source_rgb.convert("RGB"), Affine2D(fused_m), out_size, fill=(255, 255, 255))
        if retain_rgb and (skew_est.angle_deg or q_eff)
        else (source_rgb.convert("RGB") if retain_rgb else None)
    )
    tiling_info = plan.to_dict()
    if memory_capped_dpi is not None:
        tiling_info["memory_capped_dpi"] = memory_capped_dpi

    if is_blank_image(rectified):
        return None, dict(
            page=page,
            status=STATUS_EMPTY_RENDER,
            geometry=g,
            images=meta["raster"],
            native=meta["native"],
            scores={a: round(p * 100.0, 3) for a, p in zip(ANGLES, quad.probabilities, strict=False)},
            correction_cw=turn_cw,
            dpi=dpi,
            inverse=None,
            words=[],
            trust=trust.to_dict(),
            suspicious_text_layer=trust.suspicious_text_layer,
            tiling=tiling_info,
        )
    return PreparedPage(
        page=page,
        meta=meta,
        geometry=g,
        crop=crop,
        width_pt=width_pt,
        height_pt=height_pt,
        user_unit=user_unit,
        dpi=dpi,
        source_rgb=source_rgb,
        branch_a=branch_a,
        branch_b=branch_b,
        skew_est=skew_est,
        deskewed=deskewed,
        deskew_m=deskew_m,
        quad=quad,
        turn_cw=turn_cw,
        q_eff=q_eff,
        out_size=out_size,
        fused_m=fused_m,
        rectified=rectified,
        rectified_rgb=rectified_rgb,
        retain_rgb=retain_rgb,
        trust=trust,
        tiling_info=tiling_info,
        is_vector=vec_flag,
    ), None


def ocr_prepared_page(prep: PreparedPage, mode: str, *, paragraphs: bool) -> dict[str, Any]:
    """Run OCR for `mode` over an already-prepared single-pass rectified page."""
    if mode == "paddle":
        words, _ = worker.paddle(prep.rectified)
    elif mode != "ocr":
        words = _run_prepared_ocr_with_reprobe(prep, paragraphs=paragraphs)
    else:
        words = worker.tesseract(prep.rectified, prep.dpi, psm=6, paragraphs=paragraphs)

    _, matrix = device(prep.geometry, prep.dpi)
    page_inv = inverse(matrix)
    back = inverse(chain(matrix, prep.fused_m))
    for word in words:
        word["pdf_pt"] = [pt(back, p) for p in word["quad"]]
        worker.require(all(math.isfinite(v) for p in word["pdf_pt"] for v in p), "coordinate")

    dag_doc = build_page_transform_dag(
        page=prep.page,
        crop=prep.crop,
        user_unit=prep.user_unit,
        rotate=prep.geometry.get("rotate", 0),
        dpi=prep.dpi,
        out_size=prep.out_size,
        branch_a=prep.branch_a,
        branch_b=prep.branch_b,
        skew_est=prep.skew_est,
        quad=prep.quad,
        turn_cw=prep.turn_cw,
        q_eff=prep.q_eff,
        matrix=matrix,
        fused_m=prep.fused_m,
        width_pt=prep.width_pt,
        height_pt=prep.height_pt,
    )
    status = STATUS_OK if any(w["text"].strip() for w in words) else STATUS_OCR_EMPTY
    return dict(
        page=prep.page,
        status=status,
        geometry=prep.geometry,
        images=prep.meta["raster"],
        native=prep.meta["native"],
        scores={a: round(p * 100.0, 3) for a, p in zip(ANGLES, prep.quad.probabilities, strict=False)},
        correction_cw=prep.turn_cw,
        skew_deg=prep.skew_est.angle_deg,
        orientation=dag_doc["orientation"],
        branch_a=prep.branch_a.to_summary_dict(),
        branch_b=prep.branch_b.to_summary_dict(),
        seal_candidates=prep.branch_a.seal_candidates,
        transform_dag=dag_doc,
        dpi=prep.dpi,
        inverse=back,
        page_inverse=page_inv,
        _rectified_img=prep.rectified,
        _rectified_rgb=prep.rectified_rgb,
        raw_size=prep.source_rgb.size,
        rectified_size=prep.out_size,
        fused_m=prep.fused_m,
        words=words,
        trust=prep.trust.to_dict(),
        suspicious_text_layer=prep.trust.suspicious_text_layer,
        tiling=prep.tiling_info,
        pure_vector_no_text=bool(
            prep.is_vector
            and not prep.meta.get("raster")
            and not (prep.meta.get("native", {}).get("visible") or "").strip()
        ),
    )


def read(path, page: int, mode: str, preview=None) -> dict[str, Any]:
    """Prepare one PDF page and run OCR for `mode`."""
    prep, early = prepare_page_raster(path, page, mode, preview)
    if early is not None:
        return early
    if prep is None:
        raise RuntimeError("prepare_page_raster_missing_output")
    return ocr_prepared_page(prep, mode, paragraphs=preview is not None)


__all__ = [
    "ANGLES",
    "ROOT",
    "STATUS_EMPTY_RENDER",
    "STATUS_NATIVE_ONLY",
    "STATUS_OCR_EMPTY",
    "STATUS_OK",
    "STATUS_RENDER_FAILED",
    "VECTOR_OPERATORS",
    "PreparedPage",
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
    "ocr_prepared_page",
    "prepare_page_raster",
    "pt",
    "read",
    "score",
    "should_skip_ocr",
    "turn",
    "worker",
]
