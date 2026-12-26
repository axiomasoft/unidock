"""Superscript CC probe, slashed-diameter verifier, and lazy eslav ONNX 2nd voice."""

from __future__ import annotations

import re
import threading
from typing import Any

from PIL import Image, ImageOps

DARK_THR = 175
_SUP_MAP = {
    "0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴",
    "5": "⁵", "6": "⁶", "7": "⁷", "8": "⁸", "9": "⁹",
    "+": "⁺", "-": "⁻", "−": "⁻",
}
_DIAM_ESLAV_RE = re.compile(r"(?<![A-Za-zА-Яа-яЁё0-9])[фФØø](\d+)")
_LOCK = threading.Lock()
_SESSIONS_CACHE: dict[str, Any] = {"init": False, "sessions": None}


def _get_eslav_sessions() -> Any | None:
    """Lazily initialize eslav_PP-OCRv5_mobile_rec ONNX session; return None if unavailable."""
    with _LOCK:
        if _SESSIONS_CACHE["init"]:
            return _SESSIONS_CACHE["sessions"]
        _SESSIONS_CACHE["init"] = True
        try:
            import cv2  # noqa: F401
            import numpy  # noqa: F401
            import onnxruntime  # noqa: F401
            from adapters.ocr.engines.paddle_onnx import PaddleOnnxSessions, discover_paddle_weights

            layout = discover_paddle_weights()
            if layout is None or "eslav_pp_ocrv5_mobile_rec" not in layout.available_recognizers():
                return None
            sess = PaddleOnnxSessions(layout)
            sess._get_rec("eslav_pp_ocrv5_mobile_rec")
            _SESSIONS_CACHE["sessions"] = sess
            return sess
        except Exception:
            _SESSIONS_CACHE["sessions"] = None
            return None


def _ink_components(gray: Image.Image, *, thr: int = DARK_THR, min_pixels: int = 4) -> list[tuple[int, int, int, int, int, list[tuple[int, int]]]]:
    luma = gray if gray.mode == "L" else gray.convert("L")
    w, h = luma.size
    if w < 3 or h < 3:
        return []
    raw = luma.tobytes()
    vis = bytearray(w * h)
    comps: list[tuple[int, int, int, int, int, list[tuple[int, int]]]] = []
    for y in range(h):
        row = y * w
        for x in range(w):
            i = row + x
            if vis[i] or raw[i] >= thr:
                continue
            vis[i] = 1
            stack = [(x, y)]
            x0 = x1 = x
            y0 = y1 = y
            pts: list[tuple[int, int]] = []
            while stack:
                cx, cy = stack.pop()
                pts.append((cx, cy))
                if cx < x0:
                    x0 = cx
                if cx > x1:
                    x1 = cx
                if cy < y0:
                    y0 = cy
                if cy > y1:
                    y1 = cy
                for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                    if 0 <= nx < w and 0 <= ny < h:
                        ni = ny * w + nx
                        if not vis[ni] and raw[ni] < thr:
                            vis[ni] = 1
                            stack.append((nx, ny))
            if len(pts) >= min_pixels:
                comps.append((x0, y0, x1 + 1, y1 + 1, len(pts), pts))
    comps.sort(key=lambda q: (q[0], q[1]))
    return comps


def tight_ink_line_crops(clean_crop: Image.Image, *, dark_thr: int = DARK_THR) -> list[Image.Image]:
    """Split a border-stripped grayscale crop into tight padded horizontal line images."""
    gray = clean_crop if clean_crop.mode == "L" else clean_crop.convert("L")
    w, h = gray.size
    if w < 4 or h < 4:
        return []
    raw = gray.tobytes()
    row_dark = [sum(1 for x in range(w) if raw[y * w + x] < dark_thr) for y in range(h)]
    bands: list[tuple[int, int]] = []
    start = None
    for y, cnt in enumerate(row_dark):
        if cnt >= 2:
            if start is None:
                start = y
        elif start is not None:
            if y - start >= 4:
                bands.append((start, y))
            start = None
    if start is not None and h - start >= 4:
        bands.append((start, h))
    merged: list[tuple[int, int]] = []
    for a, b in bands:
        if merged and a - merged[-1][1] <= 6:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    out: list[Image.Image] = []
    for a, b in merged:
        sub = gray.crop((0, max(0, a - 2), w, min(h, b + 2)))
        inv = ImageOps.invert(sub).point(lambda v: 255 if v > 55 else 0)
        bb = inv.getbbox()
        if not bb:
            continue
        tight = sub.crop((max(0, bb[0] - 2), max(0, bb[1] - 2), min(sub.width, bb[2] + 2), min(sub.height, bb[3] + 2)))
        pad = Image.new("L", (tight.width + 12, tight.height + 8), 255)
        pad.paste(tight, (6, 4))
        out.append(pad)
    return out


def recognize_eslav_lines(clean_crop: Image.Image) -> tuple[str | None, dict[str, Any] | None]:
    """Run eslav_PP-OCRv5_mobile_rec on tight line crops; return (text, ctc_stats) or (None, None)."""
    sessions = _get_eslav_sessions()
    if sessions is None:
        return None, None
    line_imgs = tight_ink_line_crops(clean_crop)
    if not line_imgs:
        return None, None
    texts: list[str] = []
    min_margins: list[float] = []
    mean_margins: list[float] = []
    mean_entropies: list[float] = []
    mean_confs: list[float] = []
    mixed = False
    for im in line_imgs[:6]:
        try:
            res = sessions.recognize_crop_fast(im, model_id="eslav_pp_ocrv5_mobile_rec")
        except Exception:
            return None, None
        txt = str(res.get("text") or "").strip()
        if txt:
            texts.append(txt)
        min_margins.append(float(res.get("min_margin", 0.5)))
        mean_margins.append(float(res.get("mean_margin", 0.6)))
        mean_entropies.append(float(res.get("mean_entropy", 0.2)))
        mean_confs.append(float(res.get("confidence", 0.5)))
        mixed = mixed or bool(res.get("mixed_script", False))
    if not texts:
        return None, None
    stats = {
        "min_margin": round(min(min_margins), 4),
        "mean_margin": round(sum(mean_margins) / len(mean_margins), 4),
        "mean_entropy": round(sum(mean_entropies) / len(mean_entropies), 4),
        "mean_confidence": round(sum(mean_confs) / len(mean_confs), 4),
        "mixed_script": mixed,
        "engine": "eslav_pp_ocrv5_mobile_rec",
    }
    return "\n".join(texts), stats


def find_raised_superscript_comps(clean_crop: Image.Image) -> tuple[list[tuple[int, int, int, int, int, list[tuple[int, int]]]], int] | None:
    """Locate raised rightmost superscript CC(s) and baseline height, or return None."""
    comps = _ink_components(clean_crop)
    if len(comps) < 2:
        return None
    if len(comps) <= 4:
        base = max(comps, key=lambda q: (q[2] - q[0]) * (q[3] - q[1]))
        bh = base[3] - base[1]
        if bh < 8:
            return None
        sups = [
            q for q in comps
            if q != base
            and q[0] >= base[2] - 2
            and 0.5 * (q[1] + q[3]) <= base[1] + 0.35 * bh
            and q[3] <= base[1] + 0.55 * bh
            and (q[3] - q[1]) <= 0.95 * bh
        ]
        return (sups, bh) if sups else None

    # Multi-character line: compare rightmost CC against baseline median metrics.
    tall = [q for q in comps if q[4] >= 12 and (q[3] - q[1]) >= 8]
    if len(tall) < 2:
        return None
    heights = sorted(q[3] - q[1] for q in tall)
    med_h = heights[len(heights) // 2]
    base_bots = sorted(q[3] for q in tall if (q[3] - q[1]) >= 0.70 * med_h)
    if not base_bots:
        return None
    base_top = base_bots[len(base_bots) // 2] - med_h
    rightmost = max(comps, key=lambda q: q[2])
    rh = rightmost[3] - rightmost[1]
    r_cy = 0.5 * (rightmost[1] + rightmost[3])
    if rh >= 5 and rh <= 0.85 * med_h and rightmost[3] <= base_top + 0.65 * med_h and r_cy <= base_top + 0.35 * med_h:
        return ([rightmost], med_h)
    return None


def probe_superscript_cc(clean_crop: Image.Image, *, dpi: int = 300) -> tuple[str | None, Image.Image | None, float]:
    """Recognize an isolated raised superscript ('2'->'²', '3'->'³') and return base-only crop."""
    found = find_raised_superscript_comps(clean_crop)
    if found is None:
        return None, None, 0.0
    sups, _bh = found
    gray = clean_crop if clean_crop.mode == "L" else clean_crop.convert("L")
    sx0 = max(0, min(q[0] for q in sups) - 1)
    sy0 = max(0, min(q[1] for q in sups) - 1)
    sx1 = min(gray.width, max(q[2] for q in sups) + 1)
    sy1 = min(gray.height, max(q[3] for q in sups) + 1)
    if sx1 <= sx0 + 2 or sy1 <= sy0 + 2:
        return None, None, 0.0
    sc = gray.crop((sx0, sy0, sx1, sy1))
    sc_big = sc.resize((max(4, sc.width * 4), max(4, sc.height * 4)), Image.Resampling.BICUBIC)
    pad = Image.new("L", (sc_big.width + 32, sc_big.height + 32), 255)
    pad.paste(sc_big, (16, 16))

    sup_digit: str | None = None
    sup_conf = 0.0
    sessions = _get_eslav_sessions()
    if sessions is not None:
        try:
            er = sessions.recognize_crop_fast(pad, model_id="eslav_pp_ocrv5_mobile_rec")
            et = str(er.get("text") or "").strip()
            ec = float(er.get("confidence", 0.0))
            if et in _SUP_MAP and ec >= 0.80:
                sup_digit, sup_conf = et, ec
        except Exception:
            pass
    if sup_digit is None:
        from adapters.ocr.layout.page import worker

        try:
            tw = worker.tesseract(pad, dpi, psm=10)
            for w in tw:
                wt = str(w.get("text") or "").strip()
                wc = float(w.get("confidence", 0.0))
                if wt in _SUP_MAP and wc >= 50.0:
                    sup_digit, sup_conf = wt, wc / 100.0
                    break
        except Exception:
            pass
    if sup_digit is None:
        return None, None, 0.0

    # Erase superscript component pixels to obtain clean base-only crop.
    base_buf = bytearray(gray.tobytes())
    gw = gray.width
    for _x0, _y0, _x1, _y1, _n, pts in sups:
        for px, py in pts:
            base_buf[py * gw + px] = 255
    base_crop = Image.frombytes("L", gray.size, bytes(base_buf))
    return _SUP_MAP[sup_digit], base_crop, sup_conf


def has_slashed_diameter_cc(clean_crop: Image.Image) -> bool:
    """Verify anti-diagonal slash asymmetry on tall ring CCs (separates 'Ø' from Cyrillic 'ф')."""
    comps = _ink_components(clean_crop, min_pixels=8)
    for x0, y0, x1, y1, _n, pts in comps:
        gw, gh = x1 - x0, y1 - y0
        if gh < 18 or gw < 10 or gw > gh * 1.4:
            continue
        q_tl = sum(1 for px, py in pts if px - x0 < gw * 0.33 and py - y0 < gh * 0.25)
        q_tr = sum(1 for px, py in pts if px - x0 > gw * 0.67 and py - y0 < gh * 0.25)
        q_bl = sum(1 for px, py in pts if px - x0 < gw * 0.33 and py - y0 > gh * 0.75)
        q_br = sum(1 for px, py in pts if px - x0 > gw * 0.67 and py - y0 > gh * 0.75)
        if q_tr >= 5 and q_bl >= 5 and (q_tr + q_bl) >= 1.8 * max(1, q_tl + q_br):
            return True
    return False


def restore_slashed_diameter(clean_crop: Image.Image, tess_text: str, eslav_text: str | None) -> str | None:
    """Replace @<digits>/#<digits>/ф<digits>/0<digits>/<digits> with Ø<digits> when verified."""
    if not eslav_text:
        return None
    matches = list(_DIAM_ESLAV_RE.finditer(eslav_text))
    if not matches:
        return None
    has_direct_slash = any(m.group(0)[0] in ("Ø", "ø") for m in matches)
    if not has_direct_slash and not has_slashed_diameter_cc(clean_crop):
        return None
    base = (tess_text or "").strip()
    if not base:
        return None
    updated = base
    changed = False
    for m in matches:
        digits = m.group(1)
        pat = re.compile(rf"(?<![A-Za-zА-Яа-яЁё0-9])(?:[@#фФØø0]?){re.escape(digits)}(?!\d)")
        new_text, count = pat.subn(f"Ø{digits}", updated, count=1)
        if count and new_text != updated:
            updated = new_text
            changed = True
    return updated if changed else None


def prefer_eslav_second_voice(
    base_text: str,
    eslav_text: str | None,
    ctc_stats: dict[str, Any] | None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Arbitrate in favor of high-confidence 2nd voice when base text contains an OCR unknown marker."""
    base = (base_text or "").strip()
    cand = (eslav_text or "").strip()
    if not base or not cand or not ctc_stats:
        return None, None
    mean_conf = float(ctc_stats.get("mean_confidence", 0.0))
    min_margin = float(ctc_stats.get("min_margin", 0.0))
    if mean_conf < 0.90 or min_margin < 0.50:
        return None, None
    if "?" not in base or "?" in cand:
        return None, None
    if len(base.splitlines()) != len(cand.splitlines()):
        return None, None
    if len(cand) < max(1, int(0.7 * len(base))):
        return None, None
    return cand, {"kind": "eslav_high_conf", "verified": True, "conf": round(mean_conf, 4)}


__all__ = [
    "find_raised_superscript_comps",
    "has_slashed_diameter_cc",
    "prefer_eslav_second_voice",
    "probe_superscript_cc",
    "recognize_eslav_lines",
    "restore_slashed_diameter",
    "tight_ink_line_crops",
]
