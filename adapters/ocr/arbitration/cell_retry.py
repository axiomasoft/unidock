"""Cell-local rereading using clean_cell_once cache, RetryTriggerRegistry, and SymbolProbeRegistry."""

from __future__ import annotations

import re
import subprocess
from typing import Any

from adapters.common.bbox import group_boxes_into_lines
from adapters.ocr.arbitration.config import RetryPolicy
from adapters.ocr.arbitration.triggers import (
    RetryTriggerRegistry,
    TriggerContext,
    default_retry_trigger_registry,
    detect_numeric_columns,
)
from adapters.ocr.engines import worker
from adapters.ocr.geometry.affine import bounds, pt
from adapters.ocr.geometry.remap import upscale_crop_if_small
from adapters.ocr.verification.cell_clean import clean_cell_once, inset_crop, is_single_text_line, strip_cell_borders
from adapters.ocr.verification.symbol_probes import (
    ProbeContext,
    SymbolProbeRegistry,
    default_symbol_probe_registry,
    find_raised_superscript_comps,
    recognize_eslav_lines,
    recognize_numeric_voice,
)
from adapters.wire import sha

_SUPERSCRIPT_SPLIT_RE = re.compile(r"^[23]\n[^\s]{1,3}$")
_LETTER_QMARK_RE = re.compile(r"[^\s0-9]\?(?:\s|$)")
_DIAM_CAND_RE = re.compile(r"[@#][0-9]")
_DEFAULT_RETRY_POLICY = RetryPolicy()


def _ordered(hits):
    lines = group_boxes_into_lines(hits, lambda h: h[1])
    return dict(
        words=[i for ln in lines for i, _, _ in ln], text="\n".join(" ".join(s for _, _, s in ln) for ln in lines)
    )


def mapped(matrix, quad):
    return [pt(matrix, p) for p in quad]


def _is_word_within_padded_cell(
    word_box: tuple[float, float, float, float],
    cell_box: tuple[int, int, int, int],
    pad_x: float,
    pad_y: float,
    tol: float,
) -> bool:
    """Accept words touching synthetic white padding when they overlap the actual cell interior."""
    x, y, u, v = word_box
    left, top, right, bottom = cell_box
    within_padded = (
        left - pad_x - tol <= x and u <= right + pad_x + tol and top - pad_y - tol <= y and v <= bottom + pad_y + tol
    )
    overlaps_interior = u > left - tol and x < right + tol and v > top - tol and y < bottom + tol
    return within_padded and overlaps_interior


def _clamp_quad(quad, left, top, right, bottom):
    return [[max(left, min(right, p[0])), max(top, min(bottom, p[1]))] for p in quad]


def _needs_numeric_voice(variants, *, is_numeric_col: bool = False) -> bool:
    for v in variants:
        if any(ch.isascii() and ch.isdigit() for ch in v) and sum(1 for ch in v if ch in "+*/()^|[]") >= 2:
            return True
        if is_numeric_col and len(v) == 1 and v.isalpha():
            return True
    return False


def _needs_symbol_probe(variants, clean_crop, *, is_numeric_col: bool = False) -> bool:
    if _needs_numeric_voice(variants, is_numeric_col=is_numeric_col):
        return True
    for v in variants:
        if _LETTER_QMARK_RE.search(v) or _SUPERSCRIPT_SPLIT_RE.fullmatch(v) or _DIAM_CAND_RE.search(v):
            return True
        if len(v) <= 2 and v.isalpha() and find_raised_superscript_comps(clean_crop) is not None:
            return True
        if len(v) <= 6 and any(ch.isalpha() for ch in v) and any(ch.isdigit() for ch in v):
            return True
    return False


def disputed(
    image,
    cells,
    budget,
    *,
    registry: RetryTriggerRegistry | None = None,
    clean_cache: dict[tuple[int, tuple[int, int, int, int]], Any] | None = None,
    policy: RetryPolicy = _DEFAULT_RETRY_POLICY,
):
    """Select disputed cells ordered by lowest trigger priority (UnknownSymbolTrigger=-1 first)."""
    trig_reg = registry or default_retry_trigger_registry(policy)
    num_cols = detect_numeric_columns(cells)
    candidates: list[tuple[int, int]] = []
    for i, cell in enumerate(cells):
        raw_box = cell["box"]
        if len(raw_box) != 4:
            continue
        box = (int(raw_box[0]), int(raw_box[1]), int(raw_box[2]), int(raw_box[3]))
        cw, ch = box[2] - box[0], box[3] - box[1]
        if min(cw, ch) < policy.min_cell_side_px or cw * ch > policy.max_cell_area_px:
            continue
        variants = tuple(v["text"].strip() for v in cell["readings"].values() if v.get("text", "").strip())
        cols = list(cell.get("columns") or ())
        is_num_col = len(cols) == 2 and int(cols[1]) - int(cols[0]) == 1 and int(cols[0]) in num_cols
        prio = trig_reg.score(
            TriggerContext(
                image=image,
                cell=cell,
                box=box,
                variants=variants,
                clean_cache=clean_cache,
                is_numeric_col=is_num_col,
            )
        )
        if prio is not None:
            candidates.append((prio, i))
    return [i for _, i in sorted(candidates)[:budget]]


def _resolve_symbol_reading(
    cell,
    clean_crop,
    *,
    dpi: int,
    base_text: str,
    eslav_engine: Any = None,
    probe_registry: SymbolProbeRegistry | None = None,
    is_numeric_col: bool = False,
) -> tuple[str | None, dict[str, Any] | None]:
    variants = [v["text"].strip() for v in cell["readings"].values() if v.get("text", "").strip()]
    if base_text and base_text not in variants:
        variants.insert(0, base_text)
    if not _needs_symbol_probe(variants, clean_crop, is_numeric_col=is_numeric_col):
        return None, None
    eslav_text, ctc_stats = recognize_eslav_lines(clean_crop, eslav_engine=eslav_engine)
    if eslav_text and ctc_stats is not None:
        cell["readings"]["eslav"] = {"words": [], "text": eslav_text, "ctc_stats": ctc_stats}
    v6_text: str | None = None
    v6_stats: dict[str, Any] | None = None
    if _needs_numeric_voice(variants, is_numeric_col=is_numeric_col):
        v6_text, v6_stats = recognize_numeric_voice(clean_crop, eslav_engine=eslav_engine)
        if v6_text and v6_stats is not None:
            cell["readings"]["pp_ocrv6_num"] = {"words": [], "text": v6_text, "ctc_stats": v6_stats}
    prep_text = str(((cell.get("readings") or {}).get("prepared") or {}).get("text") or "").strip()
    reg = probe_registry or default_symbol_probe_registry()
    receipt = reg.run(
        ProbeContext(
            clean_crop=clean_crop,
            base_text=base_text or (variants[0] if variants else ""),
            prep_text=prep_text,
            eslav_text=eslav_text,
            ctc_stats=ctc_stats,
            dpi=dpi,
            eslav_engine=eslav_engine,
            tess_fn=worker.tesseract,
            upscale_fn=upscale_crop_if_small,
            v6_text=v6_text,
            v6_stats=v6_stats,
        )
    )
    if receipt is None:
        return None, None
    meta = {
        "kind": receipt.verifier,
        "verified": receipt.verified,
        "conf": round(float(receipt.confidence), 4),
        "receipt": receipt.to_dict(),
        **dict(receipt.evidence),
    }
    return receipt.after_text, meta


def local(
    image,
    cell,
    to_pdf,
    image_from_pdf,
    mode,
    words,
    *,
    dpi: int = 300,
    offset: int = 0,
    eslav_engine: Any = None,
    clean_cache: dict[tuple[int, tuple[int, int, int, int]], Any] | None = None,
    probe_registry: SymbolProbeRegistry | None = None,
    policy: RetryPolicy = _DEFAULT_RETRY_POLICY,
    is_numeric_col: bool = False,
):
    left, top, right, bottom = (int(v) for v in cell["box"])
    cw, ch = right - left, bottom - top
    cached = clean_cell_once(image, (left, top, right, bottom), cache=clean_cache) if clean_cache is not None else None
    raw_crop, inset_box, (ins_x, ins_y) = inset_crop(image, (left, top, right, bottom))
    if raw_crop is None:
        return dict(psm=0, dpi=dpi, crop_to_deskew=(1, 0, 0, 1, left, top), view_sha="", status="too_small")
    if cached is not None and cached.crop is not None:
        clean_crop = cached.crop
        border_flags = {
            "left": cached.border_trimmed[0] > 0,
            "right": cached.border_trimmed[2] > 0,
            "top": cached.border_trimmed[1] > 0,
            "bottom": cached.border_trimmed[3] > 0,
        }
    else:
        clean_crop, border_flags = strip_cell_borders(raw_crop)

    cap_px: float | None
    if mode == "cell_line":
        min_ratio = 2.5 if (ch < 65 or cw < 140) else 2.0
        pad, cap_px = 16, min(20.0, max(1.0, ch * 0.55))
        psm = 7 if is_single_text_line(clean_crop) else 6
    else:
        min_ratio = 1.5 if ch < 75 else 1.0
        pad, cap_px, psm = 14, (min(22.0, max(1.0, ch * 0.60)) if ch < 60 else None), 6

    view, fwd = upscale_crop_if_small(clean_crop, median_cap_px=cap_px, min_ratio=min_ratio, pad=pad)
    eff_sx, eff_sy = fwd.m[0], fwd.m[3]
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
    hits: list[tuple[int, tuple[float, float, float, float], str]] = []
    accepted_words: list[dict[str, Any]] = []
    tol = policy.outside_tol_px
    for w in results:
        if not w["text"].strip():
            continue
        quad = mapped(matrix, w["quad"])
        if not _is_word_within_padded_cell(bounds(quad), (left, top, right, bottom), pad / eff_sx, pad / eff_sy, tol):
            return dict(evidence, status="outside")
        quad = _clamp_quad(quad, float(left), float(top), float(right), float(bottom))
        w_copy = dict(w, quad=quad, pdf_pt=mapped(to_pdf, quad))
        if image_from_pdf is not None:
            w_copy["image_px"] = mapped(image_from_pdf, w_copy["pdf_pt"])
        accepted_words.append(w_copy)
        hits.append((offset + len(words) + len(hits), bounds(quad), w_copy["text"]))
    if not hits:
        return dict(evidence, status="empty")
    was_empty = not any(v.get("text", "").strip() for v in cell["readings"].values())
    if was_empty:
        alnum_words = [w for w in accepted_words if any(ch.isalnum() for ch in w["text"])]
        mean_conf = (
            (sum(float(w.get("confidence", 0.0)) for w in alnum_words) / len(alnum_words)) if alnum_words else 0.0
        )
        if not alnum_words or mean_conf < policy.empty_promote_min_conf:
            return dict(evidence, status="low_conf_empty")
    words.extend(accepted_words)
    ordered_res = _ordered(hits)
    cell["readings"][mode] = ordered_res
    if not was_empty and "cell_symbol" not in cell["readings"]:
        sym_text, sym_meta = _resolve_symbol_reading(
            cell,
            clean_crop,
            dpi=dpi,
            base_text=ordered_res["text"],
            eslav_engine=eslav_engine,
            probe_registry=probe_registry,
            is_numeric_col=is_numeric_col,
        )
        if sym_text:
            cell["readings"]["cell_symbol"] = {"words": list(ordered_res["words"]), "text": sym_text}
            cell.setdefault("attempts", {})["cell_symbol"] = {"status": "read", **(sym_meta or {})}
    return dict(evidence, status="read")


__all__ = [
    "_inset_crop",
    "_is_word_within_padded_cell",
    "_needs_symbol_probe",
    "_resolve_symbol_reading",
    "disputed",
    "local",
    "mapped",
]
_inset_crop = inset_crop
