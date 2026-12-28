"""Superscript connected-component probe using shared CC labeling and EngineRegistry."""

from __future__ import annotations

from typing import Any

from PIL import Image

from adapters.common.cc import connected_components_dark
from adapters.ocr.verification.symbol_probes.config import SymbolProbePolicy

_SUP_MAP = {
    "0": "⁰",
    "1": "¹",
    "2": "²",
    "3": "³",
    "4": "⁴",
    "5": "⁵",
    "6": "⁶",
    "7": "⁷",
    "8": "⁸",
    "9": "⁹",
    "+": "⁺",
    "-": "⁻",
    "−": "⁻",
}


def ink_components(
    gray: Image.Image, *, thr: int = 175, min_pixels: int = 4
) -> list[tuple[int, int, int, int, int, list[tuple[int, int]]]]:
    """Return sorted 4-connected dark components as `(x0, y0, x1, y1, area, pixels)`."""
    luma = gray if gray.mode == "L" else gray.convert("L")
    w, h = luma.size
    if w < 3 or h < 3:
        return []
    raw_comps = connected_components_dark(
        luma.tobytes(), w, h, thresh=thr, connectivity=4, min_area=min_pixels, keep_pixels=True
    )
    out = [(*c.bbox, c.area, list(c.pixels)) for c in raw_comps]
    out.sort(key=lambda q: (q[0], q[1]))
    return out


_DEFAULT_SYMBOL_PROBE_POLICY = SymbolProbePolicy()


def find_raised_superscript_comps(
    clean_crop: Image.Image, *, policy: SymbolProbePolicy = _DEFAULT_SYMBOL_PROBE_POLICY
) -> tuple[list[tuple[int, int, int, int, int, list[tuple[int, int]]]], int] | None:
    """Locate raised rightmost superscript CC(s) and baseline height, or return None."""
    comps = ink_components(clean_crop, thr=policy.dark_threshold)
    if len(comps) < 2:
        return None
    if len(comps) <= 4:
        base = max(comps, key=lambda q: (q[2] - q[0]) * (q[3] - q[1]))
        bh = base[3] - base[1]
        if bh < 8:
            return None
        sups = [
            q
            for q in comps
            if q != base
            and q[0] >= base[2] - 2
            and 0.5 * (q[1] + q[3]) <= base[1] + 0.35 * bh
            and q[3] <= base[1] + 0.55 * bh
            and (q[3] - q[1]) <= 0.95 * bh
        ]
        return (sups, bh) if sups else None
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
    if 5 <= rh <= 0.85 * med_h and rightmost[3] <= base_top + 0.65 * med_h and r_cy <= base_top + 0.35 * med_h:
        return ([rightmost], med_h)
    return None


def probe_superscript_cc(
    clean_crop: Image.Image,
    *,
    dpi: int = 300,
    eslav_engine: Any = None,
    tess_fn: Any = None,
    policy: SymbolProbePolicy = _DEFAULT_SYMBOL_PROBE_POLICY,
) -> tuple[str | None, Image.Image | None, float]:
    """Recognize an isolated raised superscript and return `(unicode_sup, base_crop, conf)`."""
    found = find_raised_superscript_comps(clean_crop, policy=policy)
    if found is None:
        return None, None, 0.0
    sups, _bh = found
    gray = clean_crop if clean_crop.mode == "L" else clean_crop.convert("L")
    sx0, sy0 = max(0, min(q[0] for q in sups) - 1), max(0, min(q[1] for q in sups) - 1)
    sx1, sy1 = min(gray.width, max(q[2] for q in sups) + 1), min(gray.height, max(q[3] for q in sups) + 1)
    if sx1 <= sx0 + 2 or sy1 <= sy0 + 2:
        return None, None, 0.0
    sc_big = gray.crop((sx0, sy0, sx1, sy1)).resize(
        (max(4, (sx1 - sx0) * 4), max(4, (sy1 - sy0) * 4)), Image.Resampling.BICUBIC
    )
    pad = Image.new("L", (sc_big.width + 32, sc_big.height + 32), 255)
    pad.paste(sc_big, (16, 16))
    sup_digit: str | None = None
    sup_conf = 0.0
    if eslav_engine is not None and hasattr(eslav_engine, "recognize_line"):
        er = eslav_engine.recognize_line(pad) or {}
        et, ec = str(er.get("text") or "").strip(), float(er.get("confidence", 0.0))
        if et in _SUP_MAP and ec >= policy.eslav_sup_min_conf:
            sup_digit, sup_conf = et, ec
    if sup_digit is None and tess_fn is not None:
        for w in tess_fn(pad, dpi, psm=10):
            wt, wc = str(w.get("text") or "").strip(), float(w.get("confidence", 0.0))
            if wt in _SUP_MAP and wc >= policy.tess_sup_min_conf:
                sup_digit, sup_conf = wt, wc / 100.0
                break
    if sup_digit is None:
        return None, None, 0.0
    base_buf = bytearray(gray.tobytes())
    gw = gray.width
    for _x0, _y0, _x1, _y1, _n, pts in sups:
        for px, py in pts:
            base_buf[py * gw + px] = 255
    return _SUP_MAP[sup_digit], Image.frombytes("L", gray.size, bytes(base_buf)), sup_conf


__all__ = ["find_raised_superscript_comps", "ink_components", "probe_superscript_cc"]
