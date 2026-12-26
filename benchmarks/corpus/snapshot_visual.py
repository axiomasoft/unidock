"""Local PDF/JPG OCR -> reference-snapshot/1 synthesizer (with provider re-exports)."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
from pathlib import Path
from typing import Any

from PIL import Image

from adapters.ocr.engines import local, worker
from benchmarks.corpus.snapshot_visual_provider import (
    VISUAL_CACHE_DIR,
    _crop_dims_mpt,
    synthesize_visual_with_provider,
)
from tools.eval.snapshots import validate_snapshot

__all__ = [
    "VISUAL_CACHE_DIR",
    "synthesize_visual_local",
    "synthesize_visual_with_provider",
]


def _poly_bbox_mpt(poly: list[list[float]] | None) -> list[float]:
    if not poly:
        return [0.0, 0.0, 100000.0, 20000.0]
    xs = [float(p[0]) for p in poly]
    ys = [float(p[1]) for p in poly]
    return [min(xs), min(ys), max(xs), max(ys)]


def _local_pdf_page(source_path: Path, page_req: Mapping[str, Any]) -> dict[str, Any]:
    page_no = int(page_req["page"])
    rows = local.observe(source_path, dict(page_req))
    region = rows[0] if rows else {}
    w_mpt, h_mpt = _crop_dims_mpt(region.get("crop"), region.get("unit", "1"))
    rot = int(region.get("rotate") or 0) % 360
    if rot not in (0, 90, 180, 270):
        rot = 0

    blocks: list[dict[str, Any]] = []
    cells_by_table: dict[int, list[dict[str, Any]]] = {}
    current_table_idx = -1
    for r in rows[1:]:
        kind = r.get("kind")
        if kind == "native":
            layer = str(r.get("layer") or "visible")
            blocks.append(
                {
                    "block_id": f"p{page_no}:native{r.get('number', len(blocks) + 1)}",
                    "role": "paragraph",
                    "bbox": [0.0, 0.0, w_mpt, h_mpt],
                    "text": str(r.get("text") or ""),
                    "visibility": "hidden" if layer == "hidden" else "visible",
                    "criticality": "normal",
                    "address_ref": f"page:{page_no}:native:{r.get('number', 0)}",
                }
            )
        elif kind == "table":
            current_table_idx += 1
            cells_by_table[current_table_idx] = []
        elif kind == "cell" and current_table_idx >= 0:
            cells_by_table[current_table_idx].append(r)
        elif kind == "seal":
            bb = _poly_bbox_mpt(r.get("pdf_mpt"))
            blocks.append(
                {
                    "block_id": f"p{page_no}:seal{len(blocks) + 1}",
                    "role": "stamp",
                    "bbox": bb,
                    "pdf_mpt": bb,
                    "text": f"seal:{r.get('chromatic_ratio', 0)}",
                    "visibility": "visible",
                    "criticality": "context",
                    "address_ref": f"page:{page_no}:seal:{len(blocks) + 1}",
                }
            )

    words_by_row: dict[int, dict[str, Any]] = {}
    for idx, r in enumerate(rows, 1):
        if r.get("kind") == "word":
            words_by_row[idx] = r

    for t_idx, t_cells in cells_by_table.items():
        tbl_cells: list[dict[str, Any]] = []
        max_r, max_c = 0, 0
        for c_item in t_cells:
            rr = int(c_item.get("row", 0))
            cc = int(c_item.get("col", 0))
            text = str(c_item.get("text") or c_item.get("combined") or "").strip()
            bb = _poly_bbox_mpt(c_item.get("pdf_mpt"))
            max_r = max(max_r, rr)
            max_c = max(max_c, cc)
            tbl_cells.append({"row": rr, "col": cc, "text": text, "bbox": bb})
        if tbl_cells:
            blocks.append(
                {
                    "block_id": f"p{page_no}:tbl{t_idx + 1}",
                    "role": "table",
                    "bbox": [0.0, 0.0, w_mpt, h_mpt],
                    "text": f"table {max_r + 1}x{max_c + 1}",
                    "visibility": "visible",
                    "criticality": "critical",
                    "address_ref": f"page:{page_no}:table:{t_idx + 1}",
                    "table": {"rows": max_r + 1, "cols": max_c + 1, "cells": tbl_cells},
                }
            )

    ocr_lines = [r for r in rows if r.get("kind") == "line" and r.get("profile") == "ocr"]
    for l_idx, ln in enumerate(ocr_lines, 1):
        w_ids = ln.get("words") or []
        parts = [str(words_by_row[wid]["text"]) for wid in w_ids if wid in words_by_row]
        txt = " ".join(parts).strip()
        if not txt:
            continue
        pts = [pt for wid in w_ids if wid in words_by_row for pt in (words_by_row[wid].get("pdf_mpt") or [])]
        bb = _poly_bbox_mpt(pts)
        blocks.append(
            {
                "block_id": f"p{page_no}:ocr{l_idx}",
                "role": "paragraph",
                "bbox": bb,
                "pdf_mpt": bb,
                "text": txt,
                "visibility": "visible",
                "criticality": "normal",
                "address_ref": f"page:{page_no}:ocr:{l_idx}",
            }
        )

    for g_idx, gap in enumerate(region.get("gaps") or [], 1):
        blocks.append(
            {
                "block_id": f"p{page_no}:gap{g_idx}",
                "role": "unreadable",
                "bbox": [0.0, 0.0, 100000.0, 20000.0],
                "text": f"gap:{gap}",
                "visibility": "visible",
                "criticality": "normal",
                "value_state": "gap",
                "address_ref": f"page:{page_no}:gap:{g_idx}",
            }
        )

    return {
        "page": page_no,
        "width_mpt": w_mpt,
        "height_mpt": h_mpt,
        "rotation": rot,
        "blocks": blocks,
    }


def _build_pdf_requests(source_path: Path) -> list[dict[str, Any]]:
    inv = worker.inventory(source_path)
    n_pages = int(inv.get("pages") or 0)
    reqs: list[dict[str, Any]] = []
    for pno in range(1, n_pages + 1):
        meta, _ = worker.render(source_path, pno, 72)
        geo = meta.get("geometry") or {}
        reqs.append(
            {
                "page": pno,
                "object": geo.get("object", pno),
                "rotate": geo.get("rotate", 0),
                "images": [],
            }
        )
    return reqs


def synthesize_visual_local(
    doc_meta: Mapping[str, Any],
    source_path: Path,
) -> dict[str, Any]:
    """Build local baseline reference-snapshot/1 for a PDF or JPG."""
    code = str(doc_meta["code"])
    fmt = str(doc_meta["format"]).lower()
    expected_sha = str(doc_meta["sha"])
    actual_sha = hashlib.sha256(source_path.read_bytes()).hexdigest()
    if actual_sha != expected_sha:
        raise ValueError(f"source_sha_mismatch:{code}")

    local.verify()
    pages: list[dict[str, Any]] = []
    discrepancies: list[dict[str, Any]] = []

    if fmt == "jpg":
        with Image.open(source_path) as im:
            rgb = im.convert("RGB")
            w_px, h_px = rgb.size
            w_mpt, h_mpt = round(w_px * 1000.0, 2), round(h_px * 1000.0, 2)
            words = worker.tesseract(rgb, 150, lang="rus", paragraphs=True)
        blocks: list[dict[str, Any]] = []
        lines: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
        for wd in words:
            if not str(wd.get("text") or "").strip():
                continue
            key = (int(wd.get("block", 0)), int(wd.get("paragraph", 0)), int(wd.get("line", 0)))
            lines.setdefault(key, []).append(wd)
        for idx, (_key, wds) in enumerate(sorted(lines.items()), 1):
            txt = " ".join(str(w["text"]) for w in wds).strip()
            pts = [[p[0] * 1000.0, p[1] * 1000.0] for w in wds for p in w["quad"]]
            bb = _poly_bbox_mpt(pts)
            blocks.append(
                {
                    "block_id": f"p1:ocr{idx}",
                    "role": "paragraph",
                    "bbox": bb,
                    "pdf_mpt": bb,
                    "text": txt,
                    "visibility": "visible",
                    "criticality": "normal",
                    "address_ref": f"page:1:ocr:{idx}",
                }
            )
        pages.append({"page": 1, "width_mpt": w_mpt, "height_mpt": h_mpt, "rotation": 0, "blocks": blocks})
    else:
        for req in _build_pdf_requests(source_path):
            pg = _local_pdf_page(source_path, req)
            for b in pg["blocks"]:
                if b.get("value_state") == "gap":
                    discrepancies.append({"type": "ocr_gap", "page": pg["page"], "reason": b["text"]})
            pages.append(pg)

    return validate_snapshot(
        {
            "schema": "reference-snapshot/1",
            "snapshot_id": code,
            "source_sha": expected_sha,
            "family_id": str(doc_meta["family"]),
            "cohort": "validation",
            "status": "silver",
            "provenance": {
                "generator": "local-ocr/1",
                "model": "tesseract-best",
                "reviewer": None,
                "discrepancies": discrepancies,
            },
            "pages": pages,
        }
    )
