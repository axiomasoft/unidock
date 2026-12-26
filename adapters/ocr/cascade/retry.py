"""Cell-local rereading with border stripping, reversible crop upscale, and bounded selection."""
import re
import subprocess

from adapters.ocr.geometry.remap import upscale_crop_if_small
from adapters.ocr.layout.cell_clean import has_edge_ink_bleed, is_single_text_line, strip_cell_borders
from adapters.ocr.layout.geometry import bounds
from adapters.ocr.layout.page import pt, worker
from adapters.ocr.layout.ruled import ordered
from adapters.wire import sha

_NOISE_ADJ_RE = re.compile(r"[0-9][|\[\])(!/\\^]|[|\[\])(!/\\^][0-9]")
_EDGE_NOISE_CHARS = frozenset("|[]()!\\^")
_SUPERSCRIPT_SPLIT_RE = re.compile(r"^[23]\n[^\s]{1,3}$")
_LETTER_QMARK_RE = re.compile(r"^[^\s0-9]\?$")
_TRAILING_SEP_RE = re.compile(r"^[+−-]?[0-9][0-9 .,]*[.,]$")
_HAS_DIGIT_RE = re.compile(r"[0-9]")


def mapped(matrix, quad):
    return [pt(matrix, p) for p in quad]


def _clamp_quad(quad, l, t, r, b):
    return [[max(l, min(r, p[0])), max(t, min(b, p[1]))] for p in quad]


def disputed(image, cells, budget):
    candidates = []
    for i, cell in enumerate(cells):
        l, t, r, b = (int(v) for v in cell["box"])
        cw, ch = r - l, b - t
        if min(cw, ch) < 18 or cw * ch > 400_000:
            continue
        variants = [v["text"].strip() for v in cell["readings"].values() if v.get("text", "").strip()]
        if not variants:
            ins = 2 if min(cw, ch) < 28 else 6
            if cw > 2 * ins and ch > 2 * ins:
                if sum(image.crop((l + ins, t + ins, r - ins, b - ins)).histogram()[:150]) < 35:
                    continue
            else:
                continue
            priority = 0 if cell["columns"][0] == 0 else 1
        elif any(
            _NOISE_ADJ_RE.search(v)
            or v[0] in _EDGE_NOISE_CHARS
            or v[-1] in _EDGE_NOISE_CHARS
            for v in variants
        ):
            priority = 0
        elif any(_HAS_DIGIT_RE.search(v) for v in variants) and has_edge_ink_bleed(image, (l, t, r, b)):
            priority = 0
        elif any(_SUPERSCRIPT_SPLIT_RE.fullmatch(v) or _LETTER_QMARK_RE.fullmatch(v) for v in variants):
            priority = 0
        elif cw < 140 and any(re.fullmatch(r"[+−-]?[0-9]{3,4}", v) for v in variants):
            # Narrow numeric cells commonly drop a tiny decimal comma or misread a border stroke as a trailing digit.
            priority = 0
        elif len(set(variants)) > 1 and any(c.isdecimal() for text in variants for c in text):
            priority = 0 if any(_TRAILING_SEP_RE.fullmatch(v) for v in variants) else 1
        elif any(_TRAILING_SEP_RE.fullmatch(v) for v in variants):
            priority = 0
        else:
            continue
        candidates.append((priority, i))
    return [i for _, i in sorted(candidates)[:budget]]


def local(image, cell, to_pdf, image_from_pdf, mode, words, *, dpi=300, offset=0):
    l, t, r, b = (int(v) for v in cell["box"])
    cw, ch = r - l, b - t
    ins = 1 if min(cw, ch) >= 12 else 0
    if cw <= 2 * ins or ch <= 2 * ins:
        return dict(psm=0, dpi=dpi, crop_to_deskew=(1, 0, 0, 1, l, t), view_sha="", status="too_small")
    raw_crop = image.crop((l + ins, t + ins, r - ins, b - ins))
    clean_crop, border_flags = strip_cell_borders(raw_crop)

    if mode == "cell_line":
        min_ratio = 2.5 if (ch < 65 or cw < 140) else 2.0
        pad = 16
        cap_px = min(20.0, max(1.0, ch * 0.55))
        psm = 7 if is_single_text_line(clean_crop) else 6
    else:
        min_ratio = 1.5 if ch < 75 else 1.0
        pad = 14
        cap_px = min(22.0, max(1.0, ch * 0.60)) if ch < 60 else None
        psm = 6

    view, fwd = upscale_crop_if_small(clean_crop, median_cap_px=cap_px, min_ratio=min_ratio, pad=pad)
    eff_sx = fwd.m[0]
    eff_sy = fwd.m[3]
    matrix = (1 / eff_sx, 0, 0, 1 / eff_sy, l + ins - pad / eff_sx, t + ins - pad / eff_sy)
    eff_dpi = round(dpi * eff_sx)
    evidence = dict(
        psm=psm,
        dpi=eff_dpi,
        crop_to_deskew=matrix,
        view_sha=sha(view.tobytes()),
        borders_stripped=any(border_flags.values()),
    )
    try:
        results = worker.tesseract(view, eff_dpi, psm=psm)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        return dict(evidence, status=type(exc).__name__)

    hits = []
    accepted_words = []
    tol = 4.0
    for w in results:
        if not w["text"].strip():
            continue
        quad = mapped(matrix, w["quad"])
        x, y, u, v = bounds(quad)
        if not (l - tol <= x and u <= r + tol and t - tol <= y and v <= b + tol):
            return dict(evidence, status="outside")
        quad = _clamp_quad(quad, float(l), float(t), float(r), float(b))
        w_copy = dict(w)
        w_copy["quad"] = quad
        w_copy["pdf_pt"] = mapped(to_pdf, quad)
        if image_from_pdf is not None:
            w_copy["image_px"] = mapped(image_from_pdf, w_copy["pdf_pt"])
        accepted_words.append(w_copy)
        hits.append((offset + len(words) + len(hits), bounds(quad), w_copy["text"]))
    if not hits:
        return dict(evidence, status="empty")
    # Never pollute an originally empty cell with low-confidence punctuation/border noise.
    was_empty = not any(v.get("text", "").strip() for v in cell["readings"].values())
    if was_empty:
        alnum_words = [w for w in accepted_words if any(ch.isalnum() for ch in w["text"])]
        mean_conf = (sum(float(w.get("confidence", 0.0)) for w in alnum_words) / len(alnum_words)) if alnum_words else 0.0
        if not alnum_words or mean_conf < 55.0:
            return dict(evidence, status="low_conf_empty")
    words.extend(accepted_words)
    cell["readings"][mode] = ordered(hits)
    return dict(evidence, status="read")
