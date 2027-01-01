"""Typed policy and DBNet+eslav/pp_ocrv6 supplement for ultra-sparse pages."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from adapters.common.bbox import box_iou
from adapters.ocr.geometry.affine import bounds, pt

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class SparsePageFallbackPolicy:
    """Thresholds controlling bounded DBNet+eslav supplementation on sparse pages."""

    max_prepared_words: int = 12
    min_eslav_conf: float = 0.90
    min_digit_eslav_conf: float = 0.98
    min_digit_eslav_margin: float = 0.90
    min_digit_v6_conf: float = 0.95
    overlap_iou_threshold: float = 0.20
    ink_dark_threshold: int = 185
    ink_tight_pad_px: int = 2
    sparse_line_v_overlap: float = 0.55


def _tighten_box_to_ink(
    image: Any,
    box: tuple[int, int, int, int],
    policy: SparsePageFallbackPolicy,
) -> tuple[int, int, int, int]:
    """Tighten a DBNet box to actual dark ink bounds so line height medians stay accurate."""
    x0, y0, x1, y1 = box
    if x1 <= x0 + 2 or y1 <= y0 + 2 or not hasattr(image, "crop"):
        return box
    crop = image.crop(box).convert("L")
    cw, ch = crop.size
    mask = crop.point(lambda v: 255 if v < policy.ink_dark_threshold else 0)
    bb = mask.getbbox()
    if bb is None:
        return box
    pad = policy.ink_tight_pad_px
    tx0 = max(x0, x0 + max(0, bb[0] - pad))
    ty0 = max(y0, y0 + max(0, bb[1] - pad))
    tx1 = min(x1, x0 + min(cw, bb[2] + pad))
    ty1 = min(y1, y0 + min(ch, bb[3] + pad))
    if tx1 <= tx0 or ty1 <= ty0:
        return box
    return (tx0, ty0, tx1, ty1)


def _unify_sparse_baselines(
    words: list[dict[str, Any]],
    policy: SparsePageFallbackPolicy,
) -> list[dict[str, Any]]:
    """Unify same-baseline sparse words split into separate blocks on ultra-sparse pages."""
    if len(words) < 2 or len(words) > policy.max_prepared_words:
        return words
    items = [dict(w) for w in words]
    boxes = [bounds(w["quad"]) if w.get("quad") else None for w in items]
    order = sorted(
        (i for i, b in enumerate(boxes) if b is not None),
        key=lambda i: (0.5 * (boxes[i][1] + boxes[i][3]), boxes[i][0]),  # type: ignore[index]
    )
    row_groups: list[list[int]] = []
    for idx in order:
        bb = boxes[idx]
        if bb is None:
            continue
        placed = False
        for grp in row_groups:
            ref = boxes[grp[0]]
            if ref is None:
                continue
            ov = min(bb[3], ref[3]) - max(bb[1], ref[1])
            min_h = max(1.0, min(bb[3] - bb[1], ref[3] - ref[1]))
            if ov >= policy.sparse_line_v_overlap * min_h:
                grp.append(idx)
                placed = True
                break
        if not placed:
            row_groups.append([idx])
    for grp in row_groups:
        grp.sort(key=lambda i: boxes[i][0])  # type: ignore[index]
        target_key = (
            int(items[grp[0]].get("block", 0)),
            int(items[grp[0]].get("paragraph", 0)),
            int(items[grp[0]].get("line", 0)),
        )
        for idx in grp[1:]:
            items[idx]["block"], items[idx]["paragraph"], items[idx]["line"] = target_key
    items.sort(
        key=lambda w: (
            int(w.get("block", 0)),
            int(w.get("paragraph", 0)),
            int(w.get("line", 0)),
            bounds(w["quad"])[0] if w.get("quad") else 0.0,
        )
    )
    return items


def _merge_single_char_digit_consensus(
    existing: dict[str, Any],
    crop: Any,
    eslav_res: Mapping[str, Any],
    eslav_engine: Any,
    policy: SparsePageFallbackPolicy,
) -> bool:
    """Replace an ambiguous single-char OCR token only on dual-ONNX ASCII digit agreement."""
    old_txt = str(existing.get("text") or "").strip()
    cand_txt = str(eslav_res.get("text") or "").strip()
    if len(old_txt) != 1 or len(cand_txt) != 1 or old_txt == cand_txt:
        return False
    if not (cand_txt.isascii() and cand_txt.isdigit()):
        return False
    if float(eslav_res.get("confidence", 0.0)) < policy.min_digit_eslav_conf:
        return False
    if float(eslav_res.get("min_margin", 0.0)) < policy.min_digit_eslav_margin:
        return False
    if not hasattr(eslav_engine, "recognize_numeric"):
        return False
    v6_res = eslav_engine.recognize_numeric(crop)
    if not isinstance(v6_res, Mapping):
        return False
    v6_txt = str(v6_res.get("text") or "").strip()
    v6_conf = float(v6_res.get("confidence", 0.0))
    if v6_txt != cand_txt or v6_conf < policy.min_digit_v6_conf:
        return False
    existing["text"] = cand_txt
    existing["confidence"] = str(round(min(float(eslav_res["confidence"]), v6_conf) * 100.0, 2))
    return True


def _find_matching_line(
    cbox: tuple[float, float, float, float],
    words: Sequence[dict[str, Any]],
) -> tuple[int, int, int] | None:
    cy0, cy1 = cbox[1], cbox[3]
    ch = max(1.0, cy1 - cy0)
    for w in words:
        if not w.get("quad"):
            continue
        wb = bounds(w["quad"])
        ov = min(cy1, wb[3]) - max(cy0, wb[1])
        if ov >= 0.45 * min(ch, max(1.0, wb[3] - wb[1])):
            return (int(w.get("block", 0)), int(w.get("paragraph", 0)), int(w.get("line", 0)))
    return None


_DEFAULT_SPARSE_FALLBACK_POLICY = SparsePageFallbackPolicy()


def merge_sparse_page_candidates(
    existing_words: Sequence[dict[str, Any]],
    candidates: Sequence[dict[str, Any]],
    *,
    policy: SparsePageFallbackPolicy = _DEFAULT_SPARSE_FALLBACK_POLICY,
) -> list[dict[str, Any]]:
    """Pure merge helper adding non-overlapping high-confidence DBNet+eslav tokens."""
    merged = [dict(w) for w in existing_words]
    existing_boxes = [bounds(w["quad"]) for w in merged if w.get("quad")]
    next_line = max((int(w.get("line", 0)) for w in merged), default=0) + 1
    for cand in candidates:
        txt = str(cand.get("text") or "").strip()
        conf = float(cand.get("confidence", 0.0))
        if not txt or conf < policy.min_eslav_conf:
            continue
        cbox = bounds(cand["quad"])
        if any(box_iou(cbox, eb) >= policy.overlap_iou_threshold for eb in existing_boxes):
            continue
        matched_line = _find_matching_line(cbox, merged)
        blk, par, ln = matched_line if matched_line is not None else (900, 0, next_line)
        if matched_line is None:
            next_line += 1
        merged.append(
            {
                "text": txt,
                "quad": cand["quad"],
                "confidence": str(round(conf * 100.0, 2)),
                "pdf_pt": cand["pdf_pt"],
                "block": blk,
                "paragraph": par,
                "line": ln,
            }
        )
        existing_boxes.append(cbox)
    merged.sort(
        key=lambda w: (
            int(w.get("block", 0)),
            int(w.get("paragraph", 0)),
            int(w.get("line", 0)),
            bounds(w["quad"])[0] if w.get("quad") else 0.0,
        )
    )
    return merged


def supplement_sparse_page_words(
    rectified_img: Any,
    existing_words: Sequence[dict[str, Any]],
    back_matrix: tuple[float, float, float, float, float, float],
    *,
    eslav_engine: Any = None,
    pure_vector_no_text: bool = False,
    native_visible: str = "",
    suspicious_text_layer: bool = False,
    policy: SparsePageFallbackPolicy = _DEFAULT_SPARSE_FALLBACK_POLICY,
) -> list[dict[str, Any]]:
    """Supplement ultra-sparse non-vector pages with instance-owned DBNet+eslav tokens."""
    native_trusted = bool(native_visible.strip()) and not suspicious_text_layer
    if (
        (pure_vector_no_text and not existing_words)
        or native_trusted
        or len(existing_words) >= policy.max_prepared_words
    ):
        return list(existing_words)
    if eslav_engine is None or not getattr(getattr(eslav_engine, "spec", None), "enabled", False):
        return list(existing_words)
    get_sess = getattr(eslav_engine, "_get_sessions", None)
    sess = get_sess() if callable(get_sess) else None
    if sess is None or getattr(sess.layout, "det_path", None) is None:
        return list(existing_words)
    try:
        boxes = sess.detect_boxes(rectified_img)
    except (OSError, ValueError, RuntimeError):
        return list(existing_words)
    if not boxes:
        return list(existing_words)

    out_existing = [dict(w) for w in existing_words]
    existing_boxes = [bounds(w["quad"]) for w in out_existing if w.get("quad")]
    candidates: list[dict[str, Any]] = []
    for x0, y0, x1, y1 in boxes:
        crop = rectified_img.crop((x0, y0, x1, y1))
        try:
            res = sess.recognize_crop_fast(crop, model_id="eslav_pp_ocrv5_mobile_rec")
        except (OSError, ValueError, RuntimeError):
            _LOG.debug("sparse_eslav_rec_failed")
            continue
        tx0, ty0, tx1, ty1 = _tighten_box_to_ink(rectified_img, (int(x0), int(y0), int(x1), int(y1)), policy)
        quad = [[float(tx0), float(ty0)], [float(tx1), float(ty0)], [float(tx1), float(ty1)], [float(tx0), float(ty1)]]
        cbox = (float(tx0), float(ty0), float(tx1), float(ty1))
        overlap_idx = next(
            (idx for idx, eb in enumerate(existing_boxes) if box_iou(cbox, eb) >= policy.overlap_iou_threshold),
            None,
        )
        if overlap_idx is not None:
            _merge_single_char_digit_consensus(out_existing[overlap_idx], crop, res, eslav_engine, policy)
            continue
        candidates.append(
            {
                "text": str(res.get("text") or "").strip(),
                "confidence": float(res.get("confidence", 0.0)),
                "quad": quad,
                "pdf_pt": [pt(back_matrix, p) for p in quad],
            }
        )
    merged = merge_sparse_page_candidates(out_existing, candidates, policy=policy)
    return _unify_sparse_baselines(merged, policy)


__all__ = [
    "SparsePageFallbackPolicy",
    "_tighten_box_to_ink",
    "merge_sparse_page_candidates",
    "supplement_sparse_page_words",
]
