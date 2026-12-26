"""Cell-local rereading, with a reversible crop and bounded selection."""
import re
import subprocess

from PIL import Image

from adapters.ocr.geometry.remap import upscale_crop_if_small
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
        elif any(re.search(r"[0-9][|\[\]!]|[|\[\]!][0-9]", v) for v in variants):
            priority = 0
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
    ins = max(4, min(8, int(min(r - l, b - t) * 0.12)))
    if r - l <= 2 * ins or b - t <= 2 * ins:
        return dict(psm=0, dpi=dpi, crop_to_deskew=(1, 0, 0, 1, l, t), view_sha="", status="too_small")
    crop = image.crop((l + ins, t + ins, r - ins, b - ins))
    min_ratio, pad = (1.0, 12) if mode == "cell_block" else (2.0, 12)
    cap_px = min(20.0, max(1.0, (b - t) * 0.55)) if mode == "cell_line" else None
    view, fwd = upscale_crop_if_small(crop, median_cap_px=cap_px, min_ratio=min_ratio, pad=pad)
    eff_sx = fwd.m[0]
    eff_sy = fwd.m[3]
    psm = 7 if mode == "cell_line" and b - t < 75 else 6
    matrix = (1 / eff_sx, 0, 0, 1 / eff_sy, l + ins - pad / eff_sx, t + ins - pad / eff_sy)
    eff_dpi = round(dpi * eff_sx)
    evidence = dict(psm=psm, dpi=eff_dpi, crop_to_deskew=matrix, view_sha=sha(view.tobytes()))
    try:
        results = worker.tesseract(view, eff_dpi, psm=psm)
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
