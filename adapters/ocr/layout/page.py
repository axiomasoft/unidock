"""Bounded regional orientation vote, Smart DPI/tiling, trust gates, and inverse transforms."""
import math
from pathlib import Path
import subprocess

from PIL import ImageOps

from adapters.ocr.engines import worker
from adapters.ocr.layout.geometry import chain, device, inverse, pt
from adapters.ocr.layout.tiling import deduplicate_tile_words, plan_smart_dpi_and_tiling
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
    hist = image.convert("L").histogram()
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
    for tx, ty, tw, th in plan.tiles:
        tile_img = ImageOps.autocontrast(
            _render_page(path, page, plan.dpi, tile=(tx, ty, tw, th)).convert("L")
        )
        tile_words = worker.tesseract(tile_img, plan.dpi, psm=3, paragraphs=paragraphs)
        for word in tile_words:
            shifted = dict(word)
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
    width_pt = abs(crop[2] - crop[0])
    height_pt = abs(crop[3] - crop[1])
    plan = plan_smart_dpi_and_tiling(width_pt, height_pt, user_unit=float(g.get("unit", 1.0)))
    dpi = plan.dpi if prepared else preview_dpi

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

    if prepared and plan.mode == "tiled":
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

    scores = {}
    if prepared:
        sample_dpi = min(200, dpi)
        small = _render_page(path, page, sample_dpi).convert("L")
        w, h = small.size
        sample = small.crop((w // 4, h // 5, 3 * w // 4, 4 * h // 5))
    else:
        sample_dpi = preview_dpi
        sample = thumb
    for angle in ANGLES:
        words = worker.tesseract(
            sample.rotate(-angle, expand=True),
            sample_dpi,
            psm=3 if prepared else 6,
            paragraphs=preview is not None,
        )
        scores[angle] = score(words, prepared)
        if not angle:
            base = words
    turn = decide(scores)
    image = ImageOps.autocontrast(_render_page(path, page, dpi).convert("L")) if prepared else thumb
    rotated = image.rotate(-(turn or 0), expand=True)
    if is_blank_image(rotated):
        return dict(
            page=page,
            status=STATUS_EMPTY_RENDER,
            geometry=g,
            images=meta["raster"],
            native=meta["native"],
            scores=scores,
            correction_cw=turn,
            dpi=dpi,
            inverse=None,
            words=[],
            trust=trust.to_dict(),
            suspicious_text_layer=trust.suspicious_text_layer,
            tiling=plan.to_dict(),
        )
    if mode == "paddle":
        words, _ = worker.paddle(rotated)
    elif prepared or turn:
        words = worker.tesseract(rotated, dpi, psm=3 if prepared else 6, paragraphs=preview is not None)
    else:
        words = base
    _, matrix = device(g, dpi)
    back = inverse(chain(matrix, clockwise(image.size, turn or 0)))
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
        scores=scores,
        correction_cw=turn,
        dpi=dpi,
        inverse=back,
        words=words,
        trust=trust.to_dict(),
        suspicious_text_layer=trust.suspicious_text_layer,
        tiling=plan.to_dict(),
    )
