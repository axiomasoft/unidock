"""Cross-version OCR geometry alignment (IoNew / set_IoU) mapped to fs.lib_link rows."""
from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
from typing import Any

METHOD_SEED = "ocr-alignment/1"


def method_digest(min_iou: float, min_io_new: float) -> str:
    payload = json.dumps(
        dict(method=METHOD_SEED, min_iou=round(min_iou, 6), min_io_new=round(min_io_new, 6)),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def quad_to_box(quad_or_box) -> tuple[float, float, float, float] | None:
    """Convert a 4-point quad or [x0, y0, x1, y1] box into canonical (x0, y0, x1, y1)."""
    if not quad_or_box:
        return None
    if len(quad_or_box) == 4 and all(isinstance(v, (int, float)) for v in quad_or_box):
        x0, y0, x1, y1 = (float(v) for v in quad_or_box)
        if x1 < x0:
            x0, x1 = x1, x0
        if y1 < y0:
            y0, y1 = y1, y0
        return (x0, y0, x1, y1) if (x1 > x0 and y1 > y0) else None
    if len(quad_or_box) == 4 and all(isinstance(p, (list, tuple)) and len(p) == 2 for p in quad_or_box):
        xs = [float(p[0]) for p in quad_or_box]
        ys = [float(p[1]) for p in quad_or_box]
        x0, x1 = min(xs), max(xs)
        y0, y1 = min(ys), max(ys)
        return (x0, y0, x1, y1) if (x1 > x0 and y1 > y0) else None
    return None


def box_area(box: tuple[float, float, float, float]) -> float:
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def box_intersection(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> float:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    return (ix1 - ix0) * (iy1 - iy0)


def box_iou(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> float:
    inter = box_intersection(a, b)
    if inter <= 0.0:
        return 0.0
    union = box_area(a) + box_area(b) - inter
    return (inter / union) if union > 0.0 else 0.0


def io_new(
    old_box: tuple[float, float, float, float],
    new_box: tuple[float, float, float, float],
) -> float:
    """Fraction of the new box covered by the old box (IoNew)."""
    area_new = box_area(new_box)
    if area_new <= 0.0:
        return 0.0
    return box_intersection(old_box, new_box) / area_new


def _covered_by_any(box: tuple[float, float, float, float], boxes: Sequence[tuple[float, float, float, float]]) -> bool:
    return any(b[0] <= box[0] and b[1] <= box[1] and b[2] >= box[2] and b[3] >= box[3] for b in boxes)


def set_iou(
    old_boxes: Sequence[tuple[float, float, float, float]],
    new_boxes: Sequence[tuple[float, float, float, float]],
) -> float:
    """Exact coordinate-grid set_IoU over unions of axis-aligned boxes (1:N splits / N:1 merges)."""
    if not old_boxes or not new_boxes:
        return 0.0
    xs = sorted({b[0] for b in old_boxes} | {b[2] for b in old_boxes} | {b[0] for b in new_boxes} | {b[2] for b in new_boxes})
    ys = sorted({b[1] for b in old_boxes} | {b[3] for b in old_boxes} | {b[1] for b in new_boxes} | {b[3] for b in new_boxes})
    inter = 0.0
    union = 0.0
    for i in range(len(xs) - 1):
        x0, x1 = xs[i], xs[i + 1]
        if x1 <= x0:
            continue
        dx = x1 - x0
        for j in range(len(ys) - 1):
            y0, y1 = ys[j], ys[j + 1]
            if y1 <= y0:
                continue
            cell = (x0, y0, x1, y1)
            in_old = _covered_by_any(cell, old_boxes)
            in_new = _covered_by_any(cell, new_boxes)
            if in_old or in_new:
                area = dx * (y1 - y0)
                union += area
                if in_old and in_new:
                    inter += area
    return (inter / union) if union > 0.0 else 0.0


@dataclass(frozen=True)
class AlignmentLink:
    src: str
    a: str
    dst: str
    b: str
    relation: str  # "alignment_link" | "alignment_split" | "alignment_merge"
    method: str
    certainty: float
    io_new: float
    set_iou: float

    def to_fs_link_row(self) -> dict[str, Any]:
        """Serialize strictly to migrations/pg19/001_lib.sql fs.lib_link columns."""
        return dict(
            src=self.src,
            a=self.a,
            dst=self.dst,
            b=self.b,
            relation=self.relation,
            method=self.method,
            certainty=round(max(0.0, min(1.0, self.certainty)), 6),
        )


@dataclass(frozen=True)
class AlignmentResult:
    links: tuple[AlignmentLink, ...]
    unmatched_old: tuple[str, ...]
    unmatched_new: tuple[str, ...]
    method: str


def _extract_items(records: Sequence[dict]) -> list[tuple[str, tuple[float, float, float, float]]]:
    items = []
    for idx, rec in enumerate(records, 1):
        if rec.get("kind") not in ("cell", "word"):
            continue
        box = quad_to_box(rec.get("pdf_mpt")) or quad_to_box(rec.get("box"))
        if box is None:
            continue
        ref = str(rec.get("ref") or f"row{rec.get('row', idx)}")
        items.append((ref, box))
    return items


def align_versions(
    old_records: Sequence[dict],
    new_records: Sequence[dict],
    *,
    src_snap: str,
    dst_snap: str,
    min_iou: float = 0.5,
    min_io_new: float = 0.6,
) -> AlignmentResult:
    """Align OCR records between two snapshots supporting 1:1, 1:N split and N:1 merge links."""
    method = method_digest(min_iou, min_io_new)
    old_items = _extract_items(old_records)
    new_items = _extract_items(new_records)
    old_boxes = {ref: box for ref, box in old_items}
    new_boxes = {ref: box for ref, box in new_items}

    old_to_new: dict[str, list[str]] = {}
    new_to_old: dict[str, list[str]] = {}
    for o_ref, o_box in old_items:
        for n_ref, n_box in new_items:
            iou = box_iou(o_box, n_box)
            cov_new = io_new(o_box, n_box)
            cov_old = io_new(n_box, o_box)
            if iou >= min_iou or cov_new >= min_io_new or cov_old >= min_io_new:
                old_to_new.setdefault(o_ref, []).append(n_ref)
                new_to_old.setdefault(n_ref, []).append(o_ref)

    links: list[AlignmentLink] = []
    matched_old: set[str] = set()
    matched_new: set[str] = set()

    for o_ref, n_refs in sorted(old_to_new.items()):
        o_box = old_boxes[o_ref]
        if len(n_refs) == 1:
            n_ref = n_refs[0]
            parents = new_to_old[n_ref]
            if len(parents) == 1:
                n_box = new_boxes[n_ref]
                iou = box_iou(o_box, n_box)
                cov = io_new(o_box, n_box)
                certainty = max(iou, min(1.0, cov))
                if iou >= min_iou or cov >= min_io_new:
                    links.append(AlignmentLink(src_snap, o_ref, dst_snap, n_ref, "alignment_link", method, certainty, cov, iou))
                    matched_old.add(o_ref)
                    matched_new.add(n_ref)
            else:
                # N:1 merge handled in the merge loop below.
                continue
        else:
            # 1:N split: evaluate collective set_IoU of all children against old_box.
            siou = set_iou([o_box], [new_boxes[r] for r in n_refs])
            if siou >= min_iou:
                for n_ref in sorted(n_refs):
                    cov = io_new(o_box, new_boxes[n_ref])
                    links.append(AlignmentLink(src_snap, o_ref, dst_snap, n_ref, "alignment_split", method, siou, cov, siou))
                    matched_new.add(n_ref)
                matched_old.add(o_ref)

    for n_ref, o_refs in sorted(new_to_old.items()):
        if len(o_refs) > 1 and n_ref not in matched_new:
            n_box = new_boxes[n_ref]
            siou = set_iou([old_boxes[r] for r in o_refs], [n_box])
            if siou >= min_iou:
                for o_ref in sorted(o_refs):
                    cov = io_new(old_boxes[o_ref], n_box)
                    links.append(AlignmentLink(src_snap, o_ref, dst_snap, n_ref, "alignment_merge", method, siou, cov, siou))
                    matched_old.add(o_ref)
                matched_new.add(n_ref)

    unmatched_old = tuple(sorted(r for r, _ in old_items if r not in matched_old))
    unmatched_new = tuple(sorted(r for r, _ in new_items if r not in matched_new))
    return AlignmentResult(tuple(links), unmatched_old, unmatched_new, method)
