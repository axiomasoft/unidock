"""Local PDF/JPG OCR -> reference-snapshot/1 synthesizer (with provider re-exports)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
import hashlib
from pathlib import Path
from typing import Any

from PIL import Image

from adapters.ocr.engines import worker
from adapters.ocr.service import local
from benchmarks.corpus.snapshot_visual_blocks import (
    assemble_pdf_page_blocks,
    classify_cell_decimal,
    poly_bbox_mpt,
)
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


def _local_pdf_page(
    source_path: Path,
    page_req: Mapping[str, Any],
    *,
    volume_consensus_cw: int | None = None,
) -> tuple[dict[str, Any], int | None]:
    page_no = int(page_req["page"])
    req = dict(page_req)
    if volume_consensus_cw is not None:
        req["volume_consensus_cw"] = volume_consensus_cw
    rows = local.observe(source_path, req)
    region = rows[0] if rows else {}
    w_mpt, h_mpt = _crop_dims_mpt(region.get("crop"), region.get("unit", "1"))
    rot = int(region.get("rotate") or 0) % 360
    if rot not in (0, 90, 180, 270):
        rot = 0
    if rot in (90, 270):
        w_mpt, h_mpt = h_mpt, w_mpt
    blocks = assemble_pdf_page_blocks(rows, page_no=page_no, w_mpt=w_mpt, h_mpt=h_mpt)
    prep_prof = (region.get("profiles") or {}).get("prepared") or {}
    corr = prep_prof.get("correction")
    corr_cw = int(corr) % 360 if corr in (0, 90, 180, 270) else None
    return (
        {
            "page": page_no,
            "width_mpt": w_mpt,
            "height_mpt": h_mpt,
            "rotation": rot,
            "blocks": blocks,
        },
        corr_cw,
    )


def _local_pdf_page_worker(args: tuple[str, dict[str, Any], int | None]) -> tuple[dict[str, Any], int | None]:
    src_str, req, consensus = args
    return _local_pdf_page(Path(src_str), req, volume_consensus_cw=consensus)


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


def _is_non_document_photo(rgb: Image.Image, words: list[dict[str, Any]]) -> bool:
    """Reject natural photographs without paper background or reliable document text."""
    thumb = rgb.resize((128, 128), Image.Resampling.BILINEAR)
    raw = thumb.tobytes()
    n = 128 * 128
    paper_px = 0
    for i in range(0, len(raw), 3):
        r, g, b = raw[i], raw[i + 1], raw[i + 2]
        if min(r, g, b) > 190 and (max(r, g, b) - min(r, g, b)) < 30:
            paper_px += 1
    paper_ratio = paper_px / n
    if paper_ratio >= 0.20:
        return False
    confs = sorted(float(w.get("confidence", 0.0)) for w in words if str(w.get("text") or "").strip())
    if not confs:
        return True
    med_conf = confs[len(confs) // 2]
    strong_alpha = sum(
        1
        for w in words
        if float(w.get("confidence", 0.0)) >= 70.0 and sum(c.isalpha() for c in str(w.get("text") or "")) >= 3
    )
    return med_conf < 55.0 or strong_alpha < 3


def synthesize_visual_local(
    doc_meta: Mapping[str, Any],
    source_path: Path,
    *,
    page_workers: int = 1,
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
        if not _is_non_document_photo(rgb, words):
            lines: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
            for wd in words:
                if not str(wd.get("text") or "").strip():
                    continue
                key = (int(wd.get("block", 0)), int(wd.get("paragraph", 0)), int(wd.get("line", 0)))
                lines.setdefault(key, []).append(wd)
            for idx, (_key, wds) in enumerate(sorted(lines.items()), 1):
                txt = " ".join(str(w["text"]) for w in wds).strip()
                pts = [[p[0] * 1000.0, p[1] * 1000.0] for w in wds for p in w["quad"]]
                bb = poly_bbox_mpt(pts)
                vstate, _ = classify_cell_decimal(txt)
                blocks.append(
                    {
                        "block_id": f"p1:ocr{idx}",
                        "role": "paragraph",
                        "bbox": bb,
                        "pdf_mpt": bb,
                        "text": txt,
                        "visibility": "visible",
                        "criticality": "normal",
                        "value_state": vstate,
                        "address_ref": f"page:1:ocr:{idx}",
                    }
                )
        pages.append({"page": 1, "width_mpt": w_mpt, "height_mpt": h_mpt, "rotation": 0, "blocks": blocks})
    else:
        reqs = _build_pdf_requests(source_path)
        eff_pw = max(1, min(int(page_workers), len(reqs)))
        if eff_pw > 1 and len(reqs) > 1:
            tasks = [(str(source_path), req, None) for req in reqs]
            with ProcessPoolExecutor(max_workers=eff_pw) as pool:
                results = list(pool.map(_local_pdf_page_worker, tasks))
            votes = [cw for _, cw in results if cw in (0, 90, 180, 270)]
            if votes:
                maj_cw, maj_cnt = Counter(votes).most_common(1)[0]
                if maj_cw in (90, 270) and maj_cnt >= 0.6 * len(votes):
                    for idx, (pg, cw) in enumerate(results):
                        has_gap = any(b.get("text") == "gap:orientation_ambiguous" for b in pg["blocks"])
                        has_tbl = any(b.get("role") == "table" for b in pg["blocks"])
                        if cw != maj_cw and (cw is None or has_gap or not has_tbl):
                            results[idx] = _local_pdf_page(source_path, reqs[idx], volume_consensus_cw=maj_cw)
            results.sort(key=lambda pair: int(pair[0]["page"]))
            for pg, _ in results:
                for b in pg["blocks"]:
                    if b.get("value_state") == "gap":
                        discrepancies.append({"type": "ocr_gap", "page": pg["page"], "reason": b["text"]})
                pages.append(pg)
        else:
            votes = []
            for req in reqs:
                consensus = max(set(votes), key=votes.count) if votes else None
                pg, corr_cw = _local_pdf_page(source_path, req, volume_consensus_cw=consensus)
                if corr_cw is not None and corr_cw in (0, 90, 180, 270):
                    votes.append(corr_cw)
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
