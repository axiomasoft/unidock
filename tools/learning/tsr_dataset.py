"""D15-isolated full-page TSR edge dataset extractor and dev-cohort staging builder."""

from __future__ import annotations

import gzip
import hashlib
import json
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.common.bbox import token_cut_ratio
from adapters.common.reference_review import individual_gold
from adapters.ocr.detection.channels.cv_lines import EDGE_FEATURE_NAMES, extract_cv_lines, extract_edge_features
from tools.eval.snapshots import load_archive, reserved_families, save_snapshot, validate_snapshot, write_sha256sums
from tools.learning.cohort_guard import guard_validation_disjoint
from tools.learning.gold_dataset import load_approved_gold_for_training
from tools.learning.io_utils import atomic_write_json, sha256_bytes, sha256_file
from tools.learning.layout import validate_dataset_envelope

ROOT = Path(__file__).resolve().parents[2]
TSR_SCHEMA_REF = "schemas/learning/v1/datasets/tsr-edges.json"


def _cell_boxes_px(
    table_block: Mapping[str, Any],
    *,
    width_mpt: float,
    height_mpt: float,
    img_w: int,
    img_h: int,
) -> list[tuple[float, float, float, float]]:
    sx = img_w / max(1.0, width_mpt)
    sy = img_h / max(1.0, height_mpt)
    boxes: list[tuple[float, float, float, float]] = []
    for cell in (table_block.get("table") or {}).get("cells") or ():
        bb = cell.get("bbox")
        if not isinstance(bb, Sequence) or len(bb) != 4:
            continue
        x0, y0, x1, y1 = (float(v) for v in bb)
        if x1 > x0 and y1 > y0:
            boxes.append((x0 * sx, y0 * sy, x1 * sx, y1 * sy))
    return boxes


def _label_single_edge(
    orient: str,
    pos: float,
    lo: float,
    hi: float,
    cell_boxes: Sequence[tuple[float, float, float, float]],
    *,
    tol: float,
) -> int | None:
    mid = 0.5 * (lo + hi)
    hits_interior = False
    hits_boundary = False
    for x0, y0, x1, y1 in cell_boxes:
        if orient == "H":
            if not (x0 < mid < x1):
                continue
            if y0 + tol < pos < y1 - tol:
                hits_interior = True
            elif abs(pos - y0) <= tol or abs(pos - y1) <= tol:
                hits_boundary = True
        else:
            if not (y0 < mid < y1):
                continue
            if x0 + tol < pos < x1 - tol:
                hits_interior = True
            elif abs(pos - x0) <= tol or abs(pos - x1) <= tol:
                hits_boundary = True
    if hits_interior and not hits_boundary:
        return 0
    if hits_boundary and not hits_interior:
        return 1
    return None


def _build_edge_row(
    *,
    orient: str,
    pos: float,
    lo: float,
    hi: float,
    span_total: float,
    p_cv: float,
    label: int,
    family_id: str,
    cohort: str,
    split: str,
    tokens: Sequence[Any],
    neighbor_support: float,
) -> dict[str, Any]:
    tok_cut = token_cut_ratio(orient, pos, lo, hi, tokens) if tokens else 0.0
    feats = extract_edge_features(
        {
            "p_vec": 0.0,
            "vec_observed": False,
            "p_cv": p_cv,
            "p_tsr": 0.0,
            "p_ws": 0.0,
            "ink_density": p_cv,
            "continuity_ratio": p_cv,
            "token_cut_ratio": tok_cut,
            "gap_ratio": max(0.0, 1.0 - p_cv),
            "neighbor_support": neighbor_support,
            "border_align": 0.0,
            "norm_length": min(1.0, max(0.0, (hi - lo) / max(1.0, span_total))),
        }
    )
    return {
        "family_id": family_id,
        "cohort": cohort,
        "split": split,
        "features": [round(float(v), 6) for v in feats],
        "label": int(label),
        "weight": "1.0",
    }


def extract_page_tsr_edges(
    image: Any,
    table_blocks: Sequence[Mapping[str, Any]],
    *,
    width_mpt: float,
    height_mpt: float,
    family_id: str,
    cohort: str = "development",
    split: str = "train",
    tokens: Sequence[Any] = (),
    snap_tol_px: float = 8.0,
) -> list[dict[str, Any]]:
    """Extract labeled 14-feature internal H/V edges from CV lines aligned to expected table cells."""
    if not table_blocks:
        return []
    ev = extract_cv_lines(image, tokens=tokens)
    xs, ys = list(ev.x_axes), list(ev.y_axes)
    if len(xs) < 2 or len(ys) < 2:
        return []
    all_cells = [
        bb
        for blk in table_blocks
        for bb in _cell_boxes_px(blk, width_mpt=width_mpt, height_mpt=height_mpt, img_w=image.width, img_h=image.height)
    ]
    if not all_cells:
        return []
    total_w = max(1.0, xs[-1] - xs[0])
    total_h = max(1.0, ys[-1] - ys[0])
    rows: list[dict[str, Any]] = []
    for r in range(1, len(ys) - 1):
        hp_row = ev.h_probs[r] if r < len(ev.h_probs) else ()
        for c in range(len(xs) - 1):
            label = _label_single_edge("H", ys[r], xs[c], xs[c + 1], all_cells, tol=snap_tol_px)
            if label is None:
                continue
            p_cv = float(hp_row[c]) if c < len(hp_row) else 0.0
            nbrs = [float(hp_row[k]) for k in (c - 1, c + 1) if 0 <= k < len(hp_row)]
            nbr = (sum(nbrs) / len(nbrs)) if nbrs else 0.0
            rows.append(
                _build_edge_row(
                    orient="H",
                    pos=ys[r],
                    lo=xs[c],
                    hi=xs[c + 1],
                    span_total=total_w,
                    p_cv=p_cv,
                    label=label,
                    family_id=family_id,
                    cohort=cohort,
                    split=split,
                    tokens=tokens,
                    neighbor_support=nbr,
                )
            )
    for r in range(len(ys) - 1):
        vp_row = ev.v_probs[r] if r < len(ev.v_probs) else ()
        for c in range(1, len(xs) - 1):
            label = _label_single_edge("V", xs[c], ys[r], ys[r + 1], all_cells, tol=snap_tol_px)
            if label is None:
                continue
            p_cv = float(vp_row[c]) if c < len(vp_row) else 0.0
            nbrs = [
                float(ev.v_probs[k][c]) for k in (r - 1, r + 1) if 0 <= k < len(ev.v_probs) and c < len(ev.v_probs[k])
            ]
            nbr = (sum(nbrs) / len(nbrs)) if nbrs else 0.0
            rows.append(
                _build_edge_row(
                    orient="V",
                    pos=xs[c],
                    lo=ys[r],
                    hi=ys[r + 1],
                    span_total=total_h,
                    p_cv=p_cv,
                    label=label,
                    family_id=family_id,
                    cohort=cohort,
                    split=split,
                    tokens=tokens,
                    neighbor_support=nbr,
                )
            )
    return rows


def write_tsr_edge_dataset(
    out_dir: Path,
    edge_rows: Sequence[Mapping[str, Any]],
    *,
    dataset_id: str,
    seed: int = 20261224,
    validation_snapshots_dir: Path = ROOT / "corpus/snapshots",
    source_cohort: str = "development",
) -> dict[str, Any]:
    """Validate D15 isolation and write schema-checked TSR edge dataset + trainer manifest."""
    if not edge_rows:
        raise ValueError("empty_tsr_edge_rows")
    families = sorted({str(r["family_id"]) for r in edge_rows})
    if Path(validation_snapshots_dir).is_dir():
        guard_validation_disjoint(families, validation_snapshots_dir, error_prefix="validation_family_leak_in_tsr")
    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    jsonl_lines = [
        json.dumps(
            {
                "family_id": str(r["family_id"]),
                "cohort": str(r.get("cohort") or source_cohort),
                "split": str(r.get("split") or "train"),
                "features_14": ",".join(str(v) for v in r["features"]),
                "label": str(int(r["label"])),
                "weight": str(r.get("weight") or "1.0"),
            },
            sort_keys=True,
        )
        for r in edge_rows
    ]
    gz_bytes = gzip.compress(("\n".join(jsonl_lines) + "\n").encode("utf-8"), mtime=0)
    (dest / "edges.jsonl.gz").write_bytes(gz_bytes)
    samples_payload = {"edges": [dict(r) for r in edge_rows]}
    samples_bytes = (json.dumps(samples_payload, sort_keys=True, indent=2) + "\n").encode("utf-8")
    (dest / "samples.json").write_bytes(samples_bytes)
    samples_sha = sha256_bytes(samples_bytes)
    cohorts = sorted({str(r.get("cohort") or source_cohort) for r in edge_rows})
    envelope = validate_dataset_envelope(
        {
            "schema": "learning-dataset-envelope/1",
            "model_family": "tsr_edges",
            "family_storage_schema": TSR_SCHEMA_REF,
            "dataset_id": dataset_id,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "seed": int(seed),
            "cohorts": cohorts,
            "cohort_isolation_verified": True,
            "storage": {
                "format": "jsonl.gz",
                "compression": "gzip",
                "deduplicated": False,
                "regenerable_from_cohorts": True,
                "record_count": len(edge_rows),
                "total_bytes": len(gz_bytes),
            },
            "provenance": {
                "source_cohort": source_cohort,
                "journal_path": None,
                "sha256": samples_sha,
            },
            "payload": {
                "schema": "learning-dataset-tsr-edges/1",
                "records_file": "edges.jsonl.gz",
                "feature_dim": len(EDGE_FEATURE_NAMES),
                "requires_image_crops": False,
                "row_schema": {
                    "family_id": "string",
                    "cohort": "development",
                    "split": "train",
                    "features_14": "csv_float_14",
                    "label": "0|1",
                    "weight": "decimal_string",
                },
            },
        },
        family_id="tsr_edges",
    )
    atomic_write_json(dest / "envelope.json", envelope)
    manifest = {
        "schema": "tsr-edge-dataset/1",
        "samples_file": "samples.json",
        "samples_sha256": samples_sha,
        "sample_count": len(edge_rows),
        "families": len(families),
        "epochs": 120,
        "seed": int(seed),
    }
    atomic_write_json(dest / "manifest.json", manifest)
    return manifest


def _training_evidence(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the per-file decision without copying reviewers or notes into each edge."""
    if snapshot["status"] == "silver":
        return {"status": "silver", "verifier_kind": "model", "human_verified": False}
    if not individual_gold(snapshot):
        raise ValueError("unverified_training_row:individual_review_required")
    prov = snapshot["provenance"]
    return {
        "status": snapshot["status"],
        "review_scope": prov["review_scope"],
        "verifier_kind": "human",
        "human_verified": prov["human_verified"],
        "reviewer": sha256_bytes(prov["reviewer"].encode("utf-8")),
    }


def extract_tsr_edge_dataset_from_snapshots(
    train_snapshots_dir: Path,
    unpacked_dir: Path,
    out_dir: Path,
    *,
    validation_snapshots_dir: Path = ROOT / "corpus/snapshots",
    allow_model_verified_silver: bool = False,
    max_pages: int | None = None,
    seed: int = 20261224,
) -> dict[str, Any]:
    """Build a D15-isolated TSR edge dataset from approved full-page table snapshots."""
    from adapters.ocr.engines import worker

    snaps = load_approved_gold_for_training(
        train_snapshots_dir,
        validation_snapshots_dir=validation_snapshots_dir,
        allow_model_verified_silver=allow_model_verified_silver,
    )
    files_by_sha = {
        sha256_file(p): p for p in sorted(Path(unpacked_dir).rglob("*.pdf")) if p.is_file() and not p.is_symlink()
    }
    edge_rows: list[dict[str, Any]] = []
    pages_used = 0
    for snap in snaps:
        src = files_by_sha.get(str(snap.get("source_sha") or ""))
        if src is None:
            continue
        fam = str(snap["family_id"])
        split = "validation" if (int(hashlib.sha256(fam.encode("utf-8")).hexdigest()[:8], 16) % 5 == 0) else "train"
        for pg in snap.get("pages") or ():
            tbls = [b for b in (pg.get("blocks") or ()) if b.get("role") == "table" and b.get("table")]
            if not tbls:
                continue
            if max_pages is not None and pages_used >= max_pages:
                break
            im = worker.rasterize(src, int(pg["page"]), 200)
            evidence = _training_evidence(snap)
            edge_rows.extend(
                {**row, **evidence}
                for row in extract_page_tsr_edges(
                    im,
                    tbls,
                    width_mpt=float(pg.get("width_mpt") or 595000.0),
                    height_mpt=float(pg.get("height_mpt") or 842000.0),
                    family_id=fam,
                    cohort="development",
                    split=split,
                )
            )
            pages_used += 1
    if not edge_rows:
        return {"ok": False, "reason": "no_fullpage_table_blocks_in_train_snapshots", "pages_used": pages_used}
    ds_id = f"tsr-dev-{int(time.time())}"
    manifest = write_tsr_edge_dataset(
        out_dir, edge_rows, dataset_id=ds_id, seed=seed, validation_snapshots_dir=validation_snapshots_dir
    )
    return {"ok": True, "pages_used": pages_used, **manifest}


def _synthesize_pdf_silver(src: Path, meta: Mapping[str, Any]) -> dict[str, Any]:
    from adapters.ocr.assembly.page_blocks import assemble_pdf_page_blocks
    from adapters.ocr.service import local
    from adapters.ocr.service.page_pipeline import build_pdf_requests, crop_dims_mpt

    reqs = build_pdf_requests(src)
    pages: list[dict[str, Any]] = []
    for req in reqs:
        rows = local.observe(src, req)
        region = rows[0] if rows else {}
        w_mpt, h_mpt = crop_dims_mpt(region.get("crop"), region.get("unit", "1"))
        rot = int(region.get("rotate") or 0) % 360
        rot = rot if rot in (0, 90, 180, 270) else 0
        if rot in (90, 270):
            w_mpt, h_mpt = h_mpt, w_mpt
        pno = int(req["page"])
        pages.append(
            {
                "page": pno,
                "width_mpt": w_mpt,
                "height_mpt": h_mpt,
                "rotation": rot,
                "blocks": assemble_pdf_page_blocks(rows, page_no=pno, w_mpt=w_mpt, h_mpt=h_mpt),
            }
        )
    return {
        "schema": "reference-snapshot/1",
        "snapshot_id": str(meta["code"]),
        "source_sha": str(meta["sha"]),
        "family_id": str(meta["family"]),
        "cohort": "train",
        "status": "silver",
        "provenance": {"generator": "local-ocr/1", "model": "tesseract-best", "reviewer": None, "discrepancies": []},
        "pages": pages,
    }


def build_silver_fullpage_dev_snapshots(
    unpacked_dir: Path,
    out_dir: Path,
    *,
    validation_snapshots_dir: Path = ROOT / "corpus/snapshots",
    limit: int = 10,
    synthesizer_fn: Any = None,
) -> dict[str, Any]:
    """Generate D15-isolated full-page silver table snapshots for Review Studio approval."""
    val_snaps = load_archive(validation_snapshots_dir, recursive=True)
    reserved_fams = reserved_families(val_snaps)
    reserved_shas = {str(s.get("source_sha") or "").lower() for s in val_snaps}
    pdfs = sorted(p for p in Path(unpacked_dir).rglob("*.pdf") if p.is_file() and not p.is_symlink())
    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    synth = synthesizer_fn if synthesizer_fn is not None else _synthesize_pdf_silver
    saved = skipped_overlap = with_tables = 0
    for src in pdfs:
        if saved >= limit:
            break
        digest = sha256_file(src)
        fam = src.stem.split("_")[0]
        if digest in reserved_shas or fam in reserved_fams:
            skipped_overlap += 1
            continue
        meta = {"code": f"dev-fp-{src.stem}", "format": "pdf", "sha": digest, "family": fam}
        snap = synth(src, meta)
        snap["cohort"] = "train"
        snap["status"] = "silver"
        validate_snapshot(snap)
        save_snapshot(dest, snap, compressed=True, subdir=fam, update_manifest=False)
        if any(b.get("table") for pg in snap.get("pages") or () for b in pg.get("blocks") or ()):
            with_tables += 1
        saved += 1
    write_sha256sums(dest, recursive=True)
    return {"saved": saved, "with_tables": with_tables, "skipped_overlap": skipped_overlap, "out_dir": str(dest)}


__all__ = [
    "TSR_SCHEMA_REF",
    "build_silver_fullpage_dev_snapshots",
    "extract_page_tsr_edges",
    "extract_tsr_edge_dataset_from_snapshots",
    "write_tsr_edge_dataset",
]
