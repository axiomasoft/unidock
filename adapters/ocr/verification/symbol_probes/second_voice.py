"""Tight line cropping and EngineRegistry-backed eslav / pp_ocrv6 multi-voice helpers."""

from __future__ import annotations

from difflib import SequenceMatcher
from typing import Any

from PIL import Image, ImageOps

from adapters.common.numeric import parse_decimal_strict
from adapters.ocr.contracts.readings import VerificationReceipt
from adapters.ocr.verification.symbol_probes.config import SymbolProbePolicy

_MATH_ASCII_CHARS = frozenset("0123456789+-*/().,:%= \t\n")


def _compact(text: str) -> str:
    return "".join(ch for ch in (text or "") if not ch.isspace())


def _is_ascii_numeric_expr(text: str) -> bool:
    s = (text or "").strip()
    if not s or not any(ch.isascii() and ch.isdigit() for ch in s):
        return False
    return all(ch in _MATH_ASCII_CHARS for ch in s)


def _balanced_parens(text: str) -> bool:
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def recognize_numeric_voice(
    clean_crop: Image.Image,
    *,
    eslav_engine: Any = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Run an injected EngineRegistry pp_ocrv6 numeric/ASCII 3rd voice (zero global caches)."""
    if eslav_engine is None or not hasattr(eslav_engine, "recognize_numeric"):
        return None, None
    res = eslav_engine.recognize_numeric(clean_crop)
    if not isinstance(res, dict):
        return None, None
    txt = str(res.get("text") or "").strip()
    if not txt:
        return None, None
    stats = {
        "min_margin": round(float(res.get("min_margin", 0.0)), 4),
        "mean_margin": round(float(res.get("mean_margin", 0.0)), 4),
        "mean_entropy": round(float(res.get("mean_entropy", 0.0)), 4),
        "mean_confidence": round(float(res.get("confidence", 0.0)), 4),
        "mixed_script": bool(res.get("mixed_script", False)),
        "engine": str(res.get("model_id") or "pp_ocrv6_rec_cyrillic"),
    }
    return txt, stats


_DEFAULT_SYMBOL_PROBE_POLICY = SymbolProbePolicy()


def prefer_numeric_consensus(
    base_text: str,
    eslav_text: str | None,
    eslav_stats: dict[str, Any] | None,
    v6_text: str | None,
    v6_stats: dict[str, Any] | None,
    *,
    policy: SymbolProbePolicy = _DEFAULT_SYMBOL_PROBE_POLICY,
) -> tuple[str | None, dict[str, Any] | None]:
    """Arbitrate ASCII numeric/formula cells via neutral eslav + pp_ocrv6 consensus."""
    base = (base_text or "").strip()
    v6 = " ".join((v6_text or "").split())
    esl = " ".join((eslav_text or "").split())
    if not v6 or not esl or not v6_stats or not eslav_stats:
        return None, None
    if not _is_ascii_numeric_expr(v6):
        return None, None
    v6_conf = float(v6_stats.get("mean_confidence", 0.0))
    esl_conf = float(eslav_stats.get("mean_confidence", 0.0))
    v6_margin = float(v6_stats.get("min_margin", 0.0))
    esl_margin = float(eslav_stats.get("min_margin", 0.0))
    if v6_conf < policy.v6_num_min_conf or esl_conf < policy.v6_num_confirm_eslav_min_conf:
        return None, None

    v6_c, esl_c = _compact(v6), _compact(esl)
    base_norm = " ".join(base.split())
    if v6 == base_norm:
        return None, None

    agreed_exact = v6_c == esl_c
    d_v6 = parse_decimal_strict(v6_c, reject_ambiguous_three_digit=False)
    d_esl = parse_decimal_strict(esl_c, reject_ambiguous_three_digit=False)
    agreed_dec = d_v6 is not None and d_esl is not None and d_v6 == d_esl

    reason = ""
    if agreed_exact or agreed_dec:
        if len(v6_c) == 1 and v6_c.isdigit():
            if not (
                agreed_exact
                and v6_conf >= policy.dual_digit_min_conf
                and esl_conf >= policy.dual_digit_min_conf
                and min(v6_margin, esl_margin) >= policy.dual_digit_min_margin
            ):
                return None, None
        elif (
            len(v6_c) <= 8
            and (v6_conf < policy.dual_digit_min_conf or min(v6_margin, esl_margin) < policy.dual_digit_min_margin)
            and not any(ch in "+-*/()" for ch in v6_c)
        ):
            return None, None
        reason = "dual_onnx_exact_consensus" if agreed_exact else "dual_onnx_decimal_consensus"
    elif any(ch in "+-*/()" for ch in v6_c) and _balanced_parens(v6_c):
        sim = SequenceMatcher(None, v6_c, esl_c).ratio()
        if sim >= policy.v6_num_min_similarity and v6_conf >= policy.v6_num_override_min_conf and v6_conf > esl_conf:
            reason = "formula_consensus_override"
        else:
            return None, None
    else:
        return None, None

    receipt = VerificationReceipt(
        verifier="pp_ocrv6_num_consensus",
        verified=True,
        reason=reason,
        before_text=base,
        after_text=v6,
        confidence=min(v6_conf, esl_conf),
        evidence={
            "v6_conf": round(v6_conf, 4),
            "eslav_conf": round(esl_conf, 4),
            "v6_margin": round(v6_margin, 4),
            "eslav_margin": round(esl_margin, 4),
        },
    )
    return v6, {
        "kind": "pp_ocrv6_num_consensus",
        "verified": True,
        "conf": round(min(v6_conf, esl_conf), 4),
        "receipt": receipt.to_dict(),
    }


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
    policy: SymbolProbePolicy = _DEFAULT_SYMBOL_PROBE_POLICY,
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
    policy: SymbolProbePolicy = _DEFAULT_SYMBOL_PROBE_POLICY,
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
        verifier="eslav_high_conf",
        verified=True,
        reason="ctc_margin_ok",
        before_text=base,
        after_text=cand,
        confidence=mean_conf,
        evidence={"min_margin": min_margin},
    )
    return cand, {
        "kind": "eslav_high_conf",
        "verified": True,
        "conf": round(mean_conf, 4),
        "receipt": receipt.to_dict(),
    }


__all__ = [
    "prefer_eslav_second_voice",
    "prefer_numeric_consensus",
    "recognize_eslav_lines",
    "recognize_numeric_voice",
    "tight_ink_line_crops",
]
