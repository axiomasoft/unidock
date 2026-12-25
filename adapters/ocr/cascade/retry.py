"""Cell-local rereading, with a reversible crop and bounded selection."""
import re
import subprocess

from PIL import Image, ImageOps

from adapters.ocr.layout.geometry import bounds
from adapters.ocr.layout.page import pt, worker
from adapters.ocr.layout.ruled import ordered
from adapters.wire import sha


def mapped(matrix, quad):
    return [pt(matrix, p) for p in quad]


def disputed(image, cells, budget):
    candidates = []
    for i, cell in enumerate(cells):
        l,t,r,b = cell["box"]
        if min(b-t,r-l) < 30 or (r-l)*(b-t) > 400000:
            continue
        variants = [v["text"].strip() for v in cell["readings"].values()]
        if not variants:
            if sum(image.crop((l+8,t+8,r-8,b-8)).histogram()[:140]) < 40:
                continue
            priority = 0 if cell["columns"][0] == 0 else 2
        elif len(set(variants)) > 1 and any(c.isdecimal() for text in variants for c in text):
            # A trailing separator can hide a lost decimal point or a truncated number.
            # Prioritize this over two well-formed alternatives with different separators.
            priority = 0 if any(re.fullmatch(r"[+−-]?[0-9][0-9 .,]*[.,]", v) for v in variants) else 1
        else:
            continue
        candidates.append((priority, i))
    return [i for _,i in sorted(candidates)[:budget]]


def local(image, cell, to_pdf, image_from_pdf, mode, words, *, dpi=300, offset=0):
    l, t, r, b = cell["box"]
    crop = image.crop((l+6, t+6, r-6, b-6))
    ratio, pad = (1, 12) if mode == "cell_block" else (2, 20)
    if ratio > 1:
        crop = crop.resize((crop.width*ratio, crop.height*ratio), Image.Resampling.LANCZOS)
        crop = ImageOps.autocontrast(crop)
    view = ImageOps.expand(crop, border=pad, fill=255)
    psm = 7 if mode == "cell_line" and b-t < 75 else 6
    matrix = (1/ratio, 0, 0, 1/ratio, l+6-pad/ratio, t+6-pad/ratio)
    evidence = dict(psm=psm, dpi=dpi*ratio, crop_to_deskew=matrix, view_sha=sha(view.tobytes()))
    try:
        results = worker.tesseract(view, dpi*ratio, psm=psm)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        return dict(evidence, status=type(exc).__name__)
    hits = []
    for w in results:
        if not w["text"].strip():
            continue
        quad = mapped(matrix, w["quad"])
        x, y, u, v = bounds(quad)
        if not l <= x < u <= r or not t <= y < v <= b:
            return dict(evidence, status="outside")
        w["pdf_pt"] = mapped(to_pdf, quad)
        if image_from_pdf is not None:
            w["image_px"] = mapped(image_from_pdf, w["pdf_pt"])
        hits.append((offset+len(words)+len(hits), bounds(quad), w["text"]))
    if not hits:
        return dict(evidence, status="empty")
    words.extend(w for w in results if w["text"].strip())
    cell["readings"][mode] = ordered(hits)
    return dict(evidence, status="read")
