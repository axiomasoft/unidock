"""Bounded regional orientation vote, rendering and inverse word transforms."""
import math
from pathlib import Path
import sys

from PIL import ImageOps

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/"experiments/pdf"))
import worker
from geometry import chain, device, inverse, pt

ANGLES = (0, 90, 180, 270)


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
    meta, thumb = preview or worker.render(path, page, 72)
    prepared = mode != "ocr"
    # Bound Poppler output even for oversized sheets.
    limit = math.floor(72 * math.sqrt(10_000_000/((thumb.width+1)*(thumb.height+1))))
    dpi = min(300, limit) if prepared else 72
    if not meta["raster"] and meta["native"]["visible"]:
        return dict(page=page, geometry=meta["geometry"], images=[], native=meta["native"],
                    scores={}, correction_cw=None, dpi=72, inverse=None, words=[])
    scores = {}
    if prepared:
        small = worker.poppler(path, page, min(200, dpi)).convert("L")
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
    image = ImageOps.autocontrast(worker.poppler(path, page, dpi).convert("L")) if prepared else thumb
    rotated = image.rotate(-(turn or 0), expand=True)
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
    return dict(page=page, geometry=g, images=meta["raster"], native=meta["native"],
                scores=scores, correction_cw=turn, dpi=dpi, inverse=back, words=words)
