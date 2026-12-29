"""Align reference-snapshot/1 blocks and table rows to LibreOffice PDF word spans."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.host.review.office_render import (
    _atomic_write_bytes,
    _default_cache_dir,
    _ensure_cached_pdf,
    _lock_for_sha,
)

_TOKEN_RE = re.compile(r"[^\w]+", re.UNICODE)


@dataclass(frozen=True)
class OverlayAlignmentPolicy:
    """Typed alignment knobs for matching snapshot blocks/rows to PDF print-page word spans."""

    min_match_ratio: float = 0.40
    bbox_pad_mpt: float = 1500.0
    window_lookahead: int = 160
    recovery_lookahead: int = 600
    recovery_min_hits: int = 3
    recovery_min_ratio: float = 0.70
    single_token_lookahead: int = 60
    max_span_gap: int = 16
    weak_band_before: int = 40
    weak_band_after: int = 80


DEFAULT_OVERLAY_ALIGNMENT_POLICY = OverlayAlignmentPolicy()


def _normalize_token(raw: str) -> str:
    return _TOKEN_RE.sub("", raw.lower()).strip("_")


def _tokenize(text: str) -> list[str]:
    return [tok for part in text.split() if (tok := _normalize_token(part))]


def _union_bbox(
    boxes: Sequence[tuple[float, float, float, float]],
    w_mpt: float,
    h_mpt: float,
    pad: float,
) -> list[float]:
    x0 = max(0.0, min(b[0] for b in boxes) - pad)
    y0 = max(0.0, min(b[1] for b in boxes) - pad)
    x1 = min(w_mpt, max(b[2] for b in boxes) + pad)
    y1 = min(h_mpt, max(b[3] for b in boxes) + pad)
    return [round(x0, 1), round(y0, 1), round(max(x0 + 1.0, x1), 1), round(max(y0 + 1.0, y1), 1)]


def _flatten_spans(
    pdf_spans: Mapping[str, Any],
) -> tuple[list[tuple[int, tuple[float, float, float, float], str]], dict[int, tuple[float, float]]]:
    stream: list[tuple[int, tuple[float, float, float, float], str]] = []
    dims: dict[int, tuple[float, float]] = {}
    for pg in pdf_spans.get("pages") or ():
        pno = int(pg.get("page") or 1)
        w = max(1.0, float(pg.get("width_mpt") or 595000.0))
        h = max(1.0, float(pg.get("height_mpt") or 842000.0))
        dims[pno] = (w, h)
        for sp in pg.get("spans") or ():
            bb_raw = sp.get("bbox")
            if not isinstance(bb_raw, (list, tuple)) or len(bb_raw) != 4:
                continue
            bb = (float(bb_raw[0]), float(bb_raw[1]), float(bb_raw[2]), float(bb_raw[3]))
            for tok in _tokenize(str(sp.get("text") or "")):
                stream.append((pno, bb, tok))
    return stream, dims


def _match_from_anchor(
    q_tokens: Sequence[str],
    q_pos: int,
    stream: Sequence[tuple[int, tuple[float, float, float, float], str]],
    s_anchor: int,
    max_gap: int,
) -> list[int]:
    matched: list[int] = []
    s_idx = s_anchor
    end = min(len(stream), s_anchor + len(q_tokens) * 3 + max_gap)
    for tok in q_tokens[q_pos:]:
        limit = min(end, s_idx + max_gap)
        hit = next((k for k in range(s_idx, limit) if stream[k][2] == tok), -1)
        if hit >= 0:
            matched.append(hit)
            s_idx = hit + 1
    return matched


def _find_best_match(
    q_tokens: Sequence[str],
    stream: Sequence[tuple[int, tuple[float, float, float, float], str]],
    start: int,
    end: int,
    policy: OverlayAlignmentPolicy,
) -> list[int]:
    if not q_tokens or start >= end:
        return []
    if len(q_tokens) == 1:
        target = q_tokens[0]
        return next(([k] for k in range(start, end) if stream[k][2] == target), [])

    min_hits = max(2, int(len(q_tokens) * policy.min_match_ratio + 0.999))
    anchor_offsets = sorted(
        range(min(len(q_tokens), 5)),
        key=lambda idx: len(q_tokens[idx]),
        reverse=True,
    )[:2]
    best: list[int] = []
    seen_starts: set[int] = set()
    for q_pos in anchor_offsets:
        tok = q_tokens[q_pos]
        for k in range(start, end):
            if stream[k][2] != tok or k in seen_starts:
                continue
            seen_starts.add(k)
            cand = _match_from_anchor(q_tokens, q_pos, stream, k, policy.max_span_gap)
            if len(cand) > len(best):
                best = cand
            if len(best) == len(q_tokens) - q_pos:
                break
    return best if len(best) >= min_hits else []


def _record_hits(
    out: dict[tuple[int, int], list[tuple[float, float, float, float]]],
    r_idx: int,
    hits: Sequence[int],
    stream: Sequence[tuple[int, tuple[float, float, float, float], str]],
) -> None:
    for idx in hits:
        out[(r_idx, stream[idx][0])].append(stream[idx][1])


def _match_strong_cells(
    strong: Sequence[tuple[Mapping[str, Any], list[str]]],
    stream: Sequence[tuple[int, tuple[float, float, float, float], str]],
    local_cursor: int,
    anchored: bool,
    policy: OverlayAlignmentPolicy,
) -> list[list[int]]:
    win_end = min(len(stream), local_cursor + policy.window_lookahead)
    best_hits: list[int] = []
    for _cell, toks in strong:
        hits = _find_best_match(toks, stream, local_cursor, win_end, policy)
        if not hits:
            continue
        if not best_hits or len(hits) > len(best_hits) or (len(hits) == len(best_hits) and hits[0] < best_hits[0]):
            best_hits = hits
    if best_hits:
        band_lo = max(local_cursor, best_hits[0] - policy.weak_band_before)
        band_hi = min(len(stream), best_hits[-1] + policy.weak_band_after)
        matched: list[list[int]] = [best_hits]
        for _cell, toks in strong:
            hits = _find_best_match(toks, stream, band_lo, band_hi, policy)
            if hits and hits != best_hits:
                matched.append(hits)
        return matched
    if not anchored:
        for _cell, toks in strong:
            hits = _find_best_match(toks, stream, 0, len(stream), policy)
            if hits:
                return [hits]
        return []
    rec_policy = OverlayAlignmentPolicy(
        min_match_ratio=max(policy.min_match_ratio, policy.recovery_min_ratio),
        bbox_pad_mpt=policy.bbox_pad_mpt,
        window_lookahead=policy.window_lookahead,
        recovery_lookahead=policy.recovery_lookahead,
        recovery_min_hits=policy.recovery_min_hits,
        recovery_min_ratio=policy.recovery_min_ratio,
        single_token_lookahead=policy.single_token_lookahead,
        max_span_gap=policy.max_span_gap,
        weak_band_before=policy.weak_band_before,
        weak_band_after=policy.weak_band_after,
    )
    rec_end = min(len(stream), local_cursor + policy.recovery_lookahead)
    earliest: list[int] = []
    for _cell, toks in strong:
        if len(toks) < policy.recovery_min_hits:
            continue
        hits = _find_best_match(toks, stream, local_cursor, rec_end, rec_policy)
        if len(hits) >= policy.recovery_min_hits and (not earliest or hits[0] < earliest[0]):
            earliest = hits
    return [earliest] if earliest else []


def _dedupe_row_cells(row_cells: Sequence[Mapping[str, Any]]) -> list[tuple[Mapping[str, Any], list[str]]]:
    out: list[tuple[Mapping[str, Any], list[str]]] = []
    seen: set[tuple[str, ...]] = set()
    for cell in row_cells:
        toks = _tokenize(str(cell.get("text") or ""))
        if not toks:
            continue
        key = tuple(toks)
        if key in seen:
            continue
        seen.add(key)
        out.append((cell, toks))
    return out


def _align_table_rows(
    cells: Sequence[Mapping[str, Any]],
    stream: Sequence[tuple[int, tuple[float, float, float, float], str]],
    cursor: int,
    policy: OverlayAlignmentPolicy,
) -> tuple[dict[tuple[int, int], list[tuple[float, float, float, float]]], int]:
    by_row: dict[int, list[Mapping[str, Any]]] = defaultdict(list)
    for c in cells:
        by_row[int(c.get("row") or 0)].append(c)

    out: dict[tuple[int, int], list[tuple[float, float, float, float]]] = defaultdict(list)
    local_cursor = cursor
    anchored = False

    for r_idx in sorted(by_row):
        row_cells = sorted(by_row[r_idx], key=lambda c: int(c.get("col") or 0))
        tokenized = _dedupe_row_cells(row_cells)
        if not tokenized:
            continue
        strong = sorted((pair for pair in tokenized if len(pair[1]) >= 2), key=lambda p: len(p[1]), reverse=True)
        weak = [pair for pair in tokenized if len(pair[1]) == 1]

        strong_hits = _match_strong_cells(strong, stream, local_cursor, anchored, policy)
        row_anchor_indices: list[int] = []
        for hits in strong_hits:
            _record_hits(out, r_idx, hits, stream)
            row_anchor_indices.extend(hits)

        if row_anchor_indices:
            anchored = True
            row_lo = min(row_anchor_indices)
            row_hi = max(row_anchor_indices)
            w_start = max(0, row_lo - policy.weak_band_before)
            w_end = min(len(stream), row_hi + policy.weak_band_after)
            for _cell, toks in weak:
                hits = _find_best_match(toks, stream, w_start, w_end, policy)
                if hits:
                    _record_hits(out, r_idx, hits, stream)
            local_cursor = max(local_cursor, row_lo + 1)
            continue

        w_end = min(len(stream), local_cursor + policy.single_token_lookahead)
        weak_hits: list[int] = []
        for _cell, toks in weak:
            hits = _find_best_match(toks, stream, local_cursor, w_end, policy)
            if hits:
                _record_hits(out, r_idx, hits, stream)
                weak_hits.extend(hits)
        if not anchored and len(weak_hits) >= 2:
            anchored = True
            local_cursor = max(local_cursor, min(weak_hits) + 1)
    return out, (max(cursor, local_cursor) if anchored else cursor)


def _align_paragraph_block(
    blk: Mapping[str, Any],
    stream: Sequence[tuple[int, tuple[float, float, float, float], str]],
    cursor: int,
    policy: OverlayAlignmentPolicy,
) -> tuple[dict[tuple[int | None, int], list[tuple[float, float, float, float]]], int]:
    out: dict[tuple[int | None, int], list[tuple[float, float, float, float]]] = defaultdict(list)
    toks = _tokenize(str(blk.get("text") or ""))
    if not toks:
        return out, cursor
    ahead = policy.single_token_lookahead if len(toks) == 1 else policy.window_lookahead
    hits = _find_best_match(toks, stream, cursor, min(len(stream), cursor + ahead), policy)
    if hits:
        for idx in hits:
            out[(None, stream[idx][0])].append(stream[idx][1])
        next_cursor = max(cursor, hits[-1] + 1) if len(hits) >= 2 else cursor
        return out, next_cursor
    if len(toks) >= 4:
        strict = OverlayAlignmentPolicy(
            min_match_ratio=max(0.75, policy.min_match_ratio),
            bbox_pad_mpt=policy.bbox_pad_mpt,
            window_lookahead=policy.window_lookahead,
            single_token_lookahead=policy.single_token_lookahead,
            max_span_gap=policy.max_span_gap,
        )
        hits = _find_best_match(toks, stream, 0, len(stream), strict)
        for idx in hits:
            out[(None, stream[idx][0])].append(stream[idx][1])
    return out, cursor


def _make_overlay_box(
    blk: Mapping[str, Any],
    snap_page: int,
    bbox: list[float],
    *,
    row: int | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "block_id": str(blk.get("block_id") or ""),
        "snapshot_page": int(snap_page),
        "role": str(blk.get("role") or "paragraph"),
        "criticality": str(blk.get("criticality") or "normal"),
        "bbox": bbox,
    }
    if row is not None:
        item["row"] = int(row)
    if blk.get("value_state") is not None:
        item["value_state"] = str(blk["value_state"])
    return item


def align_snapshot_to_pdf_spans(
    doc_id: str,
    snapshot: Mapping[str, Any],
    pdf_spans: Mapping[str, Any],
    *,
    policy: OverlayAlignmentPolicy = DEFAULT_OVERLAY_ALIGNMENT_POLICY,
) -> dict[str, Any]:
    """Map visible snapshot blocks and individual table rows onto LibreOffice print-page coordinates."""
    stream, dims = _flatten_spans(pdf_spans)
    boxes_by_page: dict[int, list[dict[str, Any]]] = defaultdict(list)
    cursor = 0

    for pg in snapshot.get("pages") or ():
        snap_page_no = int(pg.get("page") or 1)
        for blk in pg.get("blocks") or ():
            if blk.get("role") == "unreadable" or blk.get("visibility") == "hidden":
                continue
            tbl = blk.get("table")
            if isinstance(tbl, Mapping) and isinstance(tbl.get("cells"), list):
                cells = [c for c in tbl["cells"] if isinstance(c, Mapping) and str(c.get("text") or "").strip()]
                grouped, cursor = _align_table_rows(cells, stream, cursor, policy)
                for (r_idx, pno), bbs in sorted(grouped.items()):
                    w_mpt, h_mpt = dims.get(pno, (595000.0, 842000.0))
                    boxes_by_page[pno].append(
                        _make_overlay_box(
                            blk, snap_page_no, _union_bbox(bbs, w_mpt, h_mpt, policy.bbox_pad_mpt), row=r_idx
                        )
                    )
            else:
                grouped_p, cursor = _align_paragraph_block(blk, stream, cursor, policy)
                for (_row, pno), bbs in grouped_p.items():
                    w_mpt, h_mpt = dims.get(pno, (595000.0, 842000.0))
                    boxes_by_page[pno].append(
                        _make_overlay_box(blk, snap_page_no, _union_bbox(bbs, w_mpt, h_mpt, policy.bbox_pad_mpt))
                    )

    out_pages = [
        {
            "page": pno,
            "width_mpt": dims[pno][0],
            "height_mpt": dims[pno][1],
            "boxes": boxes_by_page.get(pno, []),
        }
        for pno in sorted(dims)
    ]
    return {
        "schema": "review-preview-overlays/1",
        "doc_id": doc_id,
        "total_pages": len(out_pages),
        "pages": out_pages,
    }


def _ensure_cached_pdf_spans(orig: Path, *, cache_dir: Path | None = None) -> dict[str, Any]:
    from adapters.ocr.engines import worker

    pdf_path, _ = _ensure_cached_pdf(orig, cache_dir=cache_dir)
    sha = hashlib.sha256(orig.read_bytes()).hexdigest()
    cdir = Path(cache_dir) if cache_dir is not None else _default_cache_dir()
    with _lock_for_sha(f"{sha}:spans"):
        spans_path = cdir / f"{sha}.spans.json"
        if spans_path.is_file():
            try:
                cached = json.loads(spans_path.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and isinstance(cached.get("pages"), list):
                    return cached
            except (OSError, json.JSONDecodeError):
                pass
        meta, _ = worker.call_render_worker({"op": "text_spans"}, pdf_path)
        payload = meta.get("text_spans")
        if not isinstance(payload, dict) or not isinstance(payload.get("pages"), list):
            raise RuntimeError("pdf_text_spans_unavailable")
        _atomic_write_bytes(
            spans_path,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        )
        return payload


def build_office_preview_overlays(
    doc_id: str,
    orig: Path,
    snapshot: Mapping[str, Any],
    *,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Compute print-page overlays for an Office document via cached LibreOffice PDF spans."""
    pdf_spans = _ensure_cached_pdf_spans(orig, cache_dir=cache_dir)
    return align_snapshot_to_pdf_spans(doc_id, snapshot, pdf_spans)


def build_visual_preview_overlays(doc_id: str, snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Project visual PDF/image snapshot bboxes into the unified review-preview-overlays/1 shape."""
    out_pages: list[dict[str, Any]] = []
    for pg in snapshot.get("pages") or ():
        pno = int(pg.get("page") or 1)
        boxes = [
            _make_overlay_box(blk, pno, [float(v) for v in (blk.get("bbox") or (0, 0, 0, 0))])
            for blk in (pg.get("blocks") or ())
        ]
        out_pages.append(
            {
                "page": pno,
                "width_mpt": float(pg.get("width_mpt") or 595000.0),
                "height_mpt": float(pg.get("height_mpt") or 842000.0),
                "boxes": boxes,
            }
        )
    return {
        "schema": "review-preview-overlays/1",
        "doc_id": doc_id,
        "total_pages": len(out_pages),
        "pages": out_pages,
    }
