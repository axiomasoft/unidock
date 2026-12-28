"""Slashed-diameter ring connected-component verifier."""

from __future__ import annotations

import re

from PIL import Image

from adapters.ocr.verification.symbol_probes.config import SymbolProbePolicy
from adapters.ocr.verification.symbol_probes.superscript import ink_components

_DIAM_ESLAV_RE = re.compile(r"(?<![A-Za-zА-Яа-яЁё0-9])[фФØø](\d+)")
_DEFAULT_SYMBOL_PROBE_POLICY = SymbolProbePolicy()


def has_slashed_diameter_cc(
    clean_crop: Image.Image, *, policy: SymbolProbePolicy = _DEFAULT_SYMBOL_PROBE_POLICY
) -> bool:
    """Verify anti-diagonal slash asymmetry on tall ring CCs (distinguishes 'Ø' from Cyrillic 'ф')."""
    for x0, y0, x1, y1, _n, pts in ink_components(clean_crop, thr=policy.dark_threshold, min_pixels=8):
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


def restore_slashed_diameter(
    clean_crop: Image.Image,
    tess_text: str,
    eslav_text: str | None,
    *,
    policy: SymbolProbePolicy = _DEFAULT_SYMBOL_PROBE_POLICY,
) -> str | None:
    """Replace @<d>/#<d>/ф<d>/0<d>/<d> with Ø<d> when geometrically verified."""
    if not eslav_text:
        return None
    matches = list(_DIAM_ESLAV_RE.finditer(eslav_text))
    if not matches:
        return None
    has_direct_slash = any(m.group(0)[0] in ("Ø", "ø") for m in matches)
    if not has_direct_slash and not has_slashed_diameter_cc(clean_crop, policy=policy):
        return None
    base = (tess_text or "").strip()
    if not base:
        return None
    updated, changed = base, False
    for m in matches:
        digits = m.group(1)
        pat = re.compile(rf"(?<![A-Za-zА-Яа-яЁё0-9])(?:[@#фФØø0]?){re.escape(digits)}(?!\d)")
        new_text, count = pat.subn(f"Ø{digits}", updated, count=1)
        if count and new_text != updated:
            updated, changed = new_text, True
    return updated if changed else None


__all__ = ["has_slashed_diameter_cc", "restore_slashed_diameter"]
