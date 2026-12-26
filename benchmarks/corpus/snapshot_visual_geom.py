"""Pure geometry, Decimal classification, and line-grouping helpers for visual snapshot assembly."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
import re
from typing import Any

from adapters.ocr.layout.geometry import device, pt

_NUM_RE = re.compile(r"^[+-]?(?:[0-9]+|[0-9]{1,3}(?:[\s\u00a0\u202f][0-9]{3})+)(?:[.,][0-9]+)?$")
_DASH_TOKENS = frozenset({"-", "–", "—", "―", "−"})


def poly_bbox_mpt(poly: Sequence[Sequence[float]] | None) -> list[float]:
    if not poly:
        return [0.0, 0.0, 100000.0, 20000.0]
    xs = [float(p[0]) for p in poly]
    ys = [float(p[1]) for p in poly]
    return [min(xs), min(ys), max(xs), max(ys)]


def _parse_crop(raw_crop: Any) -> list[float] | None:
    if not isinstance(raw_crop, Sequence) or isinstance(raw_crop, (str, bytes)) or len(raw_crop) != 4:
        return None
    try:
        vals = [float(v) for v in raw_crop]
    except (TypeError, ValueError):
        return None
    if vals[0] == vals[2] or vals[1] == vals[3]:
        return None
    return vals


def pdf_mpt_poly_to_visual_bbox(
    poly: Sequence[Sequence[float]] | None,
    *,
    crop: list[float] | None,
    unit: float,
    rotate: int,
    w_mpt: float,
    h_mpt: float,
) -> list[float]:
    """Project PDF user-space polygon (mpt, Y-up) into visual top-down bbox (mpt, Y-down)."""
    if not poly:
        return [0.0, 0.0, min(w_mpt, 100000.0), min(h_mpt, 20000.0)]
    if crop is None:
        return poly_bbox_mpt(poly)
    rot = rotate % 360
    if rot not in (0, 90, 180, 270):
        rot = 0
    geo = {"media": crop, "crop": crop, "unit": unit if unit > 0 else 1.0, "rotate": rot}
    _, mat = device(geo, 72)
    vis_pts = [pt(mat, (float(p[0]) / 1000.0, float(p[1]) / 1000.0)) for p in poly]
    xs = [max(0.0, min(w_mpt, vx * 1000.0)) for vx, _ in vis_pts]
    ys = [max(0.0, min(h_mpt, vy * 1000.0)) for _, vy in vis_pts]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    return [round(x0, 2), round(y0, 2), round(max(x0, x1), 2), round(max(y0, y1), 2)]


def union_bbox(boxes: Sequence[Sequence[float]], fallback: list[float]) -> list[float]:
    valid = [b for b in boxes if len(b) == 4 and b[2] >= b[0] and b[3] >= b[1]]
    if not valid:
        return list(fallback)
    return [
        round(min(b[0] for b in valid), 2),
        round(min(b[1] for b in valid), 2),
        round(max(b[2] for b in valid), 2),
        round(max(b[3] for b in valid), 2),
    ]


def classify_cell_decimal(text: str) -> tuple[str, bool]:
    """Return exact (value_state, is_critical_numeric) using Decimal (no float)."""
    s = (text or "").strip()
    if not s:
        return "empty", False
    if s in _DASH_TOKENS:
        return "absent", False
    norm = s.replace("\u00a0", " ").replace("\u202f", " ").replace("−", "-")
    if _NUM_RE.fullmatch(norm):
        try:
            val = Decimal(norm.replace(" ", "").replace(",", "."))
        except InvalidOperation:
            return "present", False
        if val.is_finite():
            return ("zero" if val == Decimal("0") else "present"), True
    return "present", False


_BORDER_NOISE_CHARS = frozenset("|[]()!^")


def _border_noise_count(text: str) -> int:
    return sum(1 for ch in (text or "") if ch in _BORDER_NOISE_CHARS)


def _should_prefer_retry(base_text: str, retry_text: str, ocr_text: str) -> bool:
    r = (retry_text or "").strip()
    if not r:
        return False
    b = (base_text or "").strip()
    if not b:
        return True
    # Protect long prose from truncated single-line retries.
    if len(b) > 25 and len(r) < 0.5 * len(b):
        return False
    # Prefer retry when it removes border-bleed punctuation artifacts.
    b_noise = _border_noise_count(b)
    r_noise = _border_noise_count(r)
    if b_noise > r_noise and any(ch.isalnum() for ch in r):
        return True
    # Prefer retry when it restores a valid decimal/number or fixes a spurious trailing '1' on border bleed.
    b_state, b_is_num = classify_cell_decimal(b)
    r_state, r_is_num = classify_cell_decimal(r)
    if r_is_num and not b_is_num and b_state != "absent":
        return True
    if b_is_num and r_is_num:
        if ("," not in b and "." not in b) and ("," in r or "." in r):
            return True
        b_digits = "".join(ch for ch in b if ch.isdigit())
        r_digits = "".join(ch for ch in r if ch.isdigit())
        if len(b_digits) == len(r_digits) + 1 and b_digits.endswith("1") and b_digits[:-1] == r_digits:
            if ("," in b and "," in r) or ("." in b and "." in r):
                return True
    # Prefer retry when it removes a single-letter '?' or vertical superscript split.
    if ("?" in b and "?" not in r) or ("\n" in b and len(b) <= 5 and "\n" not in r and len(r) <= 4):
        return True
    # Prefer retry when prepared and ocr disagree and retry agrees with ocr.
    o = (ocr_text or "").strip()
    if o and b != o and r == o:
        return True
    return False


def to_upright_bbox(
    bbox: Sequence[float],
    *,
    w_mpt: float,
    h_mpt: float,
    corr_cw: int,
) -> tuple[list[float], float, float]:
    """Rotate a visual bbox into upright reading space for line grouping & role classification."""
    x0, y0, x1, y1 = (float(v) for v in bbox)
    rot = corr_cw % 360
    if rot == 270:
        return [y0, w_mpt - x1, y1, w_mpt - x0], h_mpt, w_mpt
    if rot == 90:
        return [h_mpt - y1, x0, h_mpt - y0, x1], h_mpt, w_mpt
    if rot == 180:
        return [w_mpt - x1, h_mpt - y1, w_mpt - x0, h_mpt - y0], w_mpt, h_mpt
    return [x0, y0, x1, y1], w_mpt, h_mpt


def extract_cell_reading(cell_row: Mapping[str, Any]) -> tuple[str, list[int]]:
    """Read local.observe() cell `readings`, promoting clean symbol/border-stripped retries."""
    readings = cell_row.get("readings")
    chosen: Mapping[str, Any] | None = None
    if isinstance(readings, Mapping) and readings:
        attempts = cell_row.get("attempts") if isinstance(cell_row.get("attempts"), Mapping) else {}
        prep = readings.get("prepared") if isinstance(readings.get("prepared"), Mapping) else None
        ocr = readings.get("ocr") if isinstance(readings.get("ocr"), Mapping) else None
        base = prep if prep is not None else ocr
        base_text = str(base.get("text") or "").strip() if base is not None else ""
        ocr_text = str(ocr.get("text") or "").strip() if ocr is not None else ""

        chosen = base
        for rkey in ("cell_symbol", "cell_line", "cell_block"):
            cand = readings.get(rkey)
            if not isinstance(cand, Mapping):
                continue
            att = attempts.get(rkey) if isinstance(attempts, Mapping) else None
            if isinstance(att, Mapping) and att.get("status") not in (None, "read"):
                continue
            cand_text = str(cand.get("text") or "").strip()
            if rkey == "cell_symbol":
                if (
                    cand_text
                    and isinstance(att, Mapping)
                    and att.get("verified") is True
                    and not (len(base_text) > 25 and len(cand_text) < 0.5 * len(base_text))
                ):
                    chosen = cand
                    break
                continue
            if _should_prefer_retry(base_text, cand_text, ocr_text):
                chosen = cand
                break
        if chosen is None:
            for cand in readings.values():
                if isinstance(cand, Mapping):
                    chosen = cand
                    break
    if chosen is not None:
        text = str(chosen.get("text") or "").strip()
        w_ids = [int(w) for w in (chosen.get("words") or ()) if isinstance(w, int)]
        return text, w_ids
    fallback_text = str(cell_row.get("text") or cell_row.get("combined") or "").strip()
    return fallback_text, []


def _horiz_overlap_ratio(a: Sequence[float], b: Sequence[float]) -> float:
    ov = min(a[2], b[2]) - max(a[0], b[0])
    if ov <= 0:
        return 0.0
    denom = max(1.0, min(a[2] - a[0], b[2] - b[0]))
    return ov / denom


def _group_ocr_lines(
    line_items: list[tuple[str, list[float]]],
    *,
    w_mpt: float,
) -> list[list[tuple[str, list[float]]]]:
    """Group OCR lines geometrically into cohesive blocks, splitting large gaps & disjoint columns."""
    if not line_items:
        return []
    ordered = sorted(line_items, key=lambda it: (it[1][1], it[1][0]))
    heights = sorted(max(1.0, bb[3] - bb[1]) for _, bb in ordered)
    h_med = heights[len(heights) // 2]
    max_split_gap = max(1.6 * h_med, 14000.0)
    tight_merge_gap = 1.2 * h_med
    col_gap_limit = 0.08 * max(1.0, w_mpt)

    groups: list[list[tuple[str, list[float]]]] = [[ordered[0]]]
    group_boxes: list[list[float]] = [list(ordered[0][1])]
    for txt, bb in ordered[1:]:
        best_idx = -1
        best_dist = float("inf")
        for gi in range(len(groups) - 1, -1, -1):
            gb = group_boxes[gi]
            dy = bb[1] - gb[3]
            if dy > max_split_gap:
                break
            ov_ratio = _horiz_overlap_ratio(gb, bb)
            h_gap = max(0.0, max(gb[0] - bb[2], bb[0] - gb[2]))
            if ov_ratio == 0.0 and h_gap > col_gap_limit:
                continue
            if dy <= tight_merge_gap and (ov_ratio >= 0.35 or h_gap <= col_gap_limit):
                if abs(dy) < best_dist:
                    best_dist = abs(dy)
                    best_idx = gi
        if best_idx >= 0:
            groups[best_idx].append((txt, bb))
            group_boxes[best_idx] = union_bbox([group_boxes[best_idx], bb], group_boxes[best_idx])
        else:
            groups.append([(txt, bb)])
            group_boxes.append(list(bb))
    for grp in groups:
        grp.sort(key=lambda it: (it[1][1], it[1][0]))
    return groups


def _join_block_lines(line_items: Sequence[tuple[str, list[float]]]) -> str:
    """Join same-baseline fragments with space and vertically separate rows with newline."""
    rows: list[list[tuple[str, list[float]]]] = []
    for txt, bb in sorted(line_items, key=lambda it: (0.5 * (it[1][1] + it[1][3]), it[1][0])):
        if rows:
            ref = rows[-1][0][1]
            v_ov = min(ref[3], bb[3]) - max(ref[1], bb[1])
            min_h = max(1.0, min(ref[3] - ref[1], bb[3] - bb[1]))
            if v_ov >= 0.5 * min_h:
                rows[-1].append((txt, bb))
                continue
        rows.append([(txt, bb)])
    lines_out: list[str] = []
    for row in rows:
        row.sort(key=lambda it: it[1][0])
        lines_out.append(" ".join(t for t, _ in row))
    return "\n".join(lines_out).strip()


def _has_numeric_value(text: str) -> bool:
    for tok in re.split(r"[\s;:()\[\]]+", text or ""):
        if not tok:
            continue
        _, is_num = classify_cell_decimal(tok)
        if is_num:
            return True
    return False


def _assign_block_role(bbox: Sequence[float], text: str, *, w_mpt: float, h_mpt: float, h_med: float) -> str:
    """Neutral geometric role classifier (zero domain lexemes)."""
    bh = max(0.0, bbox[3] - bbox[1])
    center_x = 0.5 * (bbox[0] + bbox[2])
    centered = abs(center_x - 0.5 * w_mpt) <= 0.18 * w_mpt
    alpha_count = sum(1 for ch in text if ch.isalpha())
    if bbox[3] <= h_mpt * 0.12 and len(text) <= 160:
        return "header"
    if bbox[0] >= w_mpt * 0.50 and bbox[3] <= h_mpt * 0.22 and len(text) <= 220:
        return "header"
    if (
        bbox[1] < h_mpt * 0.25
        and (centered or bh >= 1.25 * h_med)
        and len(text) <= 180
        and "\n" not in text
        and (not _has_numeric_value(text) or alpha_count >= 4)
    ):
        return "title"
    if bbox[1] >= h_mpt * 0.92:
        return "footnote"
    return "paragraph"
