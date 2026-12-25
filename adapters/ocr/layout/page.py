"""Bounded regional orientation vote, rendering and inverse word transforms."""
import math
from pathlib import Path
import subprocess

from PIL import ImageOps

from adapters.ocr.engines import worker
from adapters.ocr.layout.geometry import chain, device, inverse, pt

ROOT = Path(__file__).resolve().parents[3]
ANGLES = (0, 90, 180, 270)
VECTOR_OPERATORS = frozenset({"m", "l", "c", "v", "y", "re", "S", "s", "f", "f*", "B", "B*"})

STATUS_OK = "OK"
STATUS_NATIVE_ONLY = "NATIVE_ONLY"
STATUS_EMPTY_RENDER = "EMPTY_RENDER"
STATUS_RENDER_FAILED = "RENDER_FAILED"
STATUS_OCR_EMPTY = "OCR_EMPTY"


class RenderFailedError(RuntimeError):
    """Poppler/PDF renderer failed to produce a page raster."""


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
    """Skip OCR only for pure native-text pages with no raster, hidden text or vector drawings."""
    native = meta.get("native") or {}
    return (
        not meta.get("raster")
        and bool(native.get("visible"))
        and not native.get("hidden")
        and not is_vector_drawing(meta, thumb)
    )


def _render_page(path, page, dpi):
    try:
        return worker.poppler(path, page, dpi)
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


def read(path, page, mode, preview=None):
    if preview is not None:
        meta, thumb = preview
    else:
        try:
            meta, thumb = worker.render(path, page, 72)
        except (ValueError, RuntimeError, OSError, TimeoutError, subprocess.TimeoutExpired) as exc:
            raise RenderFailedError(str(exc)) from exc
    prepared = mode != "ocr"
    # Bound Poppler output even for oversized sheets.
    limit = math.floor(72 * math.sqrt(10_000_000/((thumb.width+1)*(thumb.height+1))))
    dpi = min(300, limit) if prepared else 72
    if should_skip_ocr(meta, thumb):
        return dict(page=page, status=STATUS_NATIVE_ONLY, geometry=meta["geometry"], images=[],
                    native=meta["native"], scores={}, correction_cw=None, dpi=72, inverse=None, words=[])
    if not meta["native"]["visible"] and is_blank_image(thumb):
        return dict(page=page, status=STATUS_EMPTY_RENDER, geometry=meta["geometry"],
                    images=meta["raster"], native=meta["native"], scores={},
                    correction_cw=None, dpi=72, inverse=None, words=[])
    scores = {}
    if prepared:
        small = _render_page(path, page, min(200, dpi)).convert("L")
        w, h = small.size
        sample = small.crop((w//4, h//5, 3*w//4, 4*h//5))
    else:
        sample = thumb
    for angle in ANGLES:
        words = worker.tesseract(sample.rotate(-angle, expand=True), min(200, dpi) if prepared else 72,
                                 psm=3 if prepared else 6, paragraphs=preview is not None)
        scores[angle] = score(words, prepared)
        if not angle:
            base = words
    turn = decide(scores)
    image = ImageOps.autocontrast(_render_page(path, page, dpi).convert("L")) if prepared else thumb
    rotated = image.rotate(-(turn or 0), expand=True)
    if is_blank_image(rotated):
        return dict(page=page, status=STATUS_EMPTY_RENDER, geometry=meta["geometry"],
                    images=meta["raster"], native=meta["native"], scores=scores,
                    correction_cw=turn, dpi=dpi, inverse=None, words=[])
    if mode == "paddle":
        words, _ = worker.paddle(rotated)
    elif prepared or turn:
        words = worker.tesseract(rotated, dpi, psm=3 if prepared else 6, paragraphs=preview is not None)
    else:
        words = base
    g = meta["geometry"]
    _, matrix = device(g, dpi)
    back = inverse(chain(matrix, clockwise(image.size, turn or 0)))
    for word in words:
        word["pdf_pt"] = [pt(back, p) for p in word["quad"]]
        worker.require(all(math.isfinite(v) for p in word["pdf_pt"] for v in p), "coordinate")
    status = STATUS_OK if any(w["text"].strip() for w in words) else STATUS_OCR_EMPTY
    return dict(page=page, status=status, geometry=g, images=meta["raster"], native=meta["native"],
                scores=scores, correction_cw=turn, dpi=dpi, inverse=back, words=words)
