"""Cell-local rereading with border inset/stripping, superscript/diameter probe, and eslav 2nd voice."""
import re
import subprocess

from adapters.ocr.geometry.remap import upscale_crop_if_small
from adapters.ocr.layout.cell_clean import has_edge_ink_bleed, is_single_text_line, strip_cell_borders
from adapters.ocr.layout.geometry import bounds
from adapters.ocr.layout.page import pt, worker
from adapters.ocr.layout.ruled import ordered
from adapters.ocr.layout.symbol_probe import (
    find_raised_superscript_comps,
    prefer_eslav_second_voice,
    probe_superscript_cc,
    recognize_eslav_lines,
    restore_slashed_diameter,
)
from adapters.wire import sha

_NOISE_ADJ_RE = re.compile(r"[0-9][|\[\])(!/\\^]|[|\[\])(!/\\^][0-9]")
_EDGE_NOISE_CHARS = frozenset("|[]()!\\^")
_SUPERSCRIPT_SPLIT_RE = re.compile(r"^[23]\n[^\s]{1,3}$")
_LETTER_QMARK_RE = re.compile(r"[^\s0-9]\?(?:\s|$)")
_DIAM_CAND_RE = re.compile(r"[@#][0-9]")
_TRAILING_SEP_RE = re.compile(r"^[+−-]?[0-9][0-9 .,]*[.,]$")
_HAS_DIGIT_RE = re.compile(r"[0-9]")


def mapped(matrix, quad):
    return [pt(matrix, p) for p in quad]


def _clamp_quad(quad, l, t, r, b):
    return [[max(l, min(r, p[0])), max(t, min(b, p[1]))] for p in quad]


def _line_has_edge_noise(text: str) -> bool:
    for ln in text.splitlines():
        s = ln.strip()
        if s and (s[0] in _EDGE_NOISE_CHARS or s[-1] in _EDGE_NOISE_CHARS):
            return True
    return False


def _inset_crop(image, box):
    """Inset crop by 1-2 px from cell walls and trim one extra dark outer column if needed."""
    l, t, r, b = (int(v) for v in box)
    cw, ch = r - l, b - t
    ins_x = 2 if cw >= 24 else (1 if cw >= 12 else 0)
    ins_y = 2 if ch >= 24 else (1 if ch >= 12 else 0)
    x0, y0, x1, y1 = l + ins_x, t + ins_y, r - ins_x, b - ins_y
    if x1 <= x0 + 2 or y1 <= y0 + 2:
        return None, (l, t, r, b), (ins_x, ins_y)
    crop = image.crop((x0, y0, x1, y1)).convert("L")
    wc, hc = crop.size
    if wc >= 8 and hc >= 8:
        raw = crop.tobytes()
        v_thr = max(4, int(hc * 0.55))
        if sum(1 for y in range(hc) if raw[y * wc] < 175) >= v_thr:
            x0 += 1
            ins_x += 1
        if x1 - x0 >= 6 and sum(1 for y in range(hc) if raw[y * wc + (wc - 1)] < 175) >= v_thr:
            x1 -= 1
        crop = image.crop((x0, y0, x1, y1)).convert("L")
    return crop, (x0, y0, x1, y1), (ins_x, ins_y)


def _needs_symbol_probe(variants, clean_crop) -> bool:
    for v in variants:
        if _LETTER_QMARK_RE.search(v) or _SUPERSCRIPT_SPLIT_RE.fullmatch(v) or _DIAM_CAND_RE.search(v):
            return True
        if len(v) <= 2 and v.isalpha() and find_raised_superscript_comps(clean_crop) is not None:
            return True
        if len(v) <= 6 and any(ch.isalpha() for ch in v) and any(ch.isdigit() for ch in v):
            return True
    return False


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
        elif any(_NOISE_ADJ_RE.search(v) or _line_has_edge_noise(v) for v in variants):
            priority = 0
        elif any(_HAS_DIGIT_RE.search(v) for v in variants) and has_edge_ink_bleed(image, (l, t, r, b)):
            priority = 0
        elif any(
            _SUPERSCRIPT_SPLIT_RE.fullmatch(v)
            or _LETTER_QMARK_RE.search(v)
            or _DIAM_CAND_RE.search(v)
            for v in variants
        ):
            priority = -1
        elif any(len(v) <= 2 and v.isalpha() for v in variants):
            raw_probe, _bx, _ins = _inset_crop(image, (l, t, r, b))
            if raw_probe is not None:
                clean_p, _ = strip_cell_borders(raw_probe)
                if find_raised_superscript_comps(clean_p) is not None:
                    priority = 0
                else:
                    continue
            else:
                continue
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


def _resolve_symbol_reading(cell, clean_crop, *, dpi: int, base_text: str) -> tuple[str | None, dict | None]:
    """Combine CC superscript probe + eslav ONNX 2nd voice for symbolic/numeric cells."""
    variants = [v["text"].strip() for v in cell["readings"].values() if v.get("text", "").strip()]
    if base_text and base_text not in variants:
        variants.insert(0, base_text)
    if not _needs_symbol_probe(variants, clean_crop):
        return None, None
    eslav_text, ctc_stats = recognize_eslav_lines(clean_crop)
    if eslav_text and ctc_stats is not None:
        cell["readings"]["eslav"] = {"words": [], "text": eslav_text, "ctc_stats": ctc_stats}

    prep_text = str(((cell.get("readings") or {}).get("prepared") or {}).get("text") or "").strip()
    cur = base_text or (variants[0] if variants else "")
    sup_char, base_crop, sup_conf = probe_superscript_cc(clean_crop, dpi=dpi)
    if sup_char is not None:
        # Prefer clean original prepared text when single-line retry introduced a spurious leading char.
        q_base = prep_text if (prep_text and _LETTER_QMARK_RE.search(prep_text) and len(prep_text) < len(cur)) else cur
        if q_base and _LETTER_QMARK_RE.search(q_base):
            resolved = re.sub(r"([^\s0-9])\?(?=\s|$)", rf"\1{sup_char}", q_base, count=1)
            return resolved, {"kind": "superscript_qmark", "sup": sup_char, "verified": True, "conf": round(sup_conf, 4)}
        if (len(cur) <= 4 or _SUPERSCRIPT_SPLIT_RE.fullmatch(cur)) and base_crop is not None:
            b_txt = ""
            try:
                tw = worker.tesseract(
                    upscale_crop_if_small(base_crop, median_cap_px=20.0, min_ratio=2.5, pad=16)[0],
                    dpi,
                    psm=10,
                )
                b_txt = "".join(str(w.get("text") or "").strip() for w in tw).strip()
            except Exception:
                b_txt = ""
            if not b_txt and eslav_text:
                b_txt = eslav_text.splitlines()[0].strip()
            if len(b_txt) == 1 and b_txt.isalpha():
                # Normalize isolated lowercase unit glyph (tesseract psm=10 often capitalizes it).
                b_txt = b_txt.lower()
            elif not b_txt and len(cur) == 1 and cur.isalpha():
                b_txt = cur.lower()
            if len(b_txt) == 1 and b_txt.isalpha():
                return f"{b_txt}{sup_char}", {"kind": "superscript_cc", "sup": sup_char, "verified": True, "conf": round(sup_conf, 4)}

    diam = restore_slashed_diameter(clean_crop, cur, eslav_text)
    if diam is not None:
        return diam, {
            "kind": "slashed_diameter",
            "eslav_used": True,
            "verified": True,
            "conf": round(float((ctc_stats or {}).get("mean_confidence", 0.9)), 4),
        }
    return prefer_eslav_second_voice(cur, eslav_text, ctc_stats)


def local(image, cell, to_pdf, image_from_pdf, mode, words, *, dpi=300, offset=0):
    l, t, r, b = (int(v) for v in cell["box"])
    cw, ch = r - l, b - t
    raw_crop, inset_box, (ins_x, ins_y) = _inset_crop(image, (l, t, r, b))
    if raw_crop is None:
        return dict(psm=0, dpi=dpi, crop_to_deskew=(1, 0, 0, 1, l, t), view_sha="", status="too_small")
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
    matrix = (1 / eff_sx, 0, 0, 1 / eff_sy, inset_box[0] - pad / eff_sx, inset_box[1] - pad / eff_sy)
    eff_dpi = round(dpi * eff_sx)
    evidence = dict(
        psm=psm,
        dpi=eff_dpi,
        crop_to_deskew=matrix,
        view_sha=sha(view.tobytes()),
        borders_stripped=any(border_flags.values()),
        inset=[ins_x, ins_y],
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
    ordered_res = ordered(hits)
    cell["readings"][mode] = ordered_res
    if not was_empty and "cell_symbol" not in cell["readings"]:
        sym_text, sym_meta = _resolve_symbol_reading(cell, clean_crop, dpi=dpi, base_text=ordered_res["text"])
        if sym_text:
            cell["readings"]["cell_symbol"] = {"words": list(ordered_res["words"]), "text": sym_text}
            cell.setdefault("attempts", {})["cell_symbol"] = {"status": "read", **(sym_meta or {})}
    return dict(evidence, status="read")
