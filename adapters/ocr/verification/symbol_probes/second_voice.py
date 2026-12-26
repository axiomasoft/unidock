"""Tight line cropping and EngineRegistry-backed eslav 2nd-voice helper (zero global caches)."""

from __future__ import annotations

from typing import Any

from PIL import Image, ImageOps

from adapters.ocr.contracts.readings import VerificationReceipt
from adapters.ocr.verification.symbol_probes.config import SymbolProbePolicy


def tight_ink_line_crops(clean_crop: Image.Image, *, dark_thr: int = 175) -> list[Image.Image]:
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
        if cnt >= 2 and start is None:
            start = y
        elif cnt < 2 and start is not None:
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
        bb = ImageOps.invert(sub).point(lambda v: 255 if v > 55 else 0).getbbox()
        if not bb:
            continue
        tight = sub.crop((max(0, bb[0] - 2), max(0, bb[1] - 2), min(sub.width, bb[2] + 2), min(sub.height, bb[3] + 2)))
        pad = Image.new("L", (tight.width + 12, tight.height + 8), 255)
        pad.paste(tight, (6, 4))
        out.append(pad)
    return out


def recognize_eslav_lines(
    clean_crop: Image.Image,
    *,
    eslav_engine: Any = None,
    policy: SymbolProbePolicy = SymbolProbePolicy(),
) -> tuple[str | None, dict[str, Any] | None]:
    """Run an injected EngineRegistry EslavLineRecognizer on tight line crops (no global cache)."""
    if eslav_engine is None:
        return None, None
    line_imgs = tight_ink_line_crops(clean_crop, dark_thr=policy.dark_threshold)
    if not line_imgs:
        return None, None
    texts: list[str] = []
    min_margins: list[float] = []
    mean_margins: list[float] = []
    mean_entropies: list[float] = []
    mean_confs: list[float] = []
    mixed = False
    for im in line_imgs[: policy.max_lines]:
        res = eslav_engine.recognize_line(im) if hasattr(eslav_engine, "recognize_line") else None
        if not isinstance(res, dict):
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


def prefer_eslav_second_voice(
    base_text: str,
    eslav_text: str | None,
    ctc_stats: dict[str, Any] | None,
    *,
    policy: SymbolProbePolicy = SymbolProbePolicy(),
) -> tuple[str | None, dict[str, Any] | None]:
    """Arbitrate in favor of high-confidence 2nd voice when base text contains an OCR unknown marker."""
    base, cand = (base_text or "").strip(), (eslav_text or "").strip()
    if not base or not cand or not ctc_stats:
        return None, None
    mean_conf = float(ctc_stats.get("mean_confidence", 0.0))
    min_margin = float(ctc_stats.get("min_margin", 0.0))
    if mean_conf < policy.eslav_min_conf or min_margin < policy.eslav_min_margin:
        return None, None
    if "?" not in base or "?" in cand or len(base.splitlines()) != len(cand.splitlines()):
        return None, None
    if len(cand) < max(1, int(policy.eslav_min_len_ratio * len(base))):
        return None, None
    receipt = VerificationReceipt(
        verifier="eslav_high_conf", verified=True, reason="ctc_margin_ok",
        before_text=base, after_text=cand, confidence=mean_conf, evidence={"min_margin": min_margin},
    )
    return cand, {"kind": "eslav_high_conf", "verified": True, "conf": round(mean_conf, 4), "receipt": receipt.to_dict()}


__all__ = ["prefer_eslav_second_voice", "recognize_eslav_lines", "tight_ink_line_crops"]
