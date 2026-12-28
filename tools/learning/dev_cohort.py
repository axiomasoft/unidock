"""Reproducible synthetic crop generator and D15-isolated development cohort helpers."""

from __future__ import annotations

import hashlib
import io
import json
import time
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from adapters.ocr.engines.critic_v2 import CRITIC_IMAGE_HEIGHT, CRITIC_IMAGE_WIDTH
from adapters.wire import sha
from tools.eval.snapshots import load_archive, reserved_families, write_sha256sums
from tools.learning.gold_dataset import (
    evaluate_gold_training_readiness,
    load_approved_gold_for_training,
)
from tools.learning.io_utils import atomic_write_json as _atomic_write_json
from tools.learning.synthetic import SyntheticCellGenerator
from tools.learning.trainers.registry import default_trainer_registry

ROOT = Path(__file__).resolve().parents[2]
SYNTHETIC_MANIFEST = "manifest.json"
COHORT_POLICY_FILE = "cohort-policy.json"


def generate_synthetic_crops(
    out_dir: Path,
    *,
    count: int = 5000,
    seed: int = 20261224,
) -> dict[str, Any]:
    """Generate deterministic RGB 48x192 synthetic crops with SHA-256 manifest (outside Git)."""
    if count <= 0:
        raise ValueError("count_must_be_positive")
    target = Path(out_dir)
    crops_dir = target / "crops"
    crops_dir.mkdir(parents=True, exist_ok=True)
    gen = SyntheticCellGenerator(seed=seed)
    samples = gen.generate(count)
    entries: list[dict[str, Any]] = []
    for sample in samples:
        rel = f"crops/{sample.sample_id}.png"
        dest = target / rel
        buf = io.BytesIO()
        sample.image.save(buf, format="PNG")
        raw = buf.getvalue()
        digest = hashlib.sha256(raw).hexdigest()
        if not (dest.is_file() and dest.stat().st_size == len(raw) and dest.read_bytes() == raw):
            dest.write_bytes(raw)
        entries.append(
            {
                "sample_id": sample.sample_id,
                "family_id": sample.family_id,
                "cohort": "synthetic",
                "text": sample.text,
                "defects": dict(sample.defects),
                "ink_bleed": sample.ink_bleed,
                "sha256": digest,
                "file": rel,
            }
        )
    manifest = {
        "schema": "synthetic-crops/1",
        "count": len(entries),
        "seed": int(seed),
        "image_size": [CRITIC_IMAGE_WIDTH, CRITIC_IMAGE_HEIGHT],
        "fonts": [str(p) for p in gen.font_paths],
        "entries": entries,
    }
    _atomic_write_json(target / SYNTHETIC_MANIFEST, manifest)
    return {
        "schema": "synthetic-crops/1",
        "out_dir": str(target),
        "count": len(entries),
        "seed": int(seed),
        "fonts_count": len(gen.font_paths),
        "manifest": str(target / SYNTHETIC_MANIFEST),
    }


def verify_synthetic_dir(
    synth_dir: Path,
    *,
    spot_check: int = 25,
    full_verify: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Validate synthetic manifest and verify PNG SHA-256 digests (spot-check or full)."""
    base = Path(synth_dir)
    manifest_path = base / SYNTHETIC_MANIFEST
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return 0, {"available": False, "count": 0, "reason": "missing_manifest"}
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if data.get("schema") != "synthetic-crops/1":
        raise ValueError(f"unsupported_synthetic_schema:{data.get('schema')}")
    entries: list[dict[str, Any]] = list(data.get("entries") or ())
    declared = int(data.get("count", len(entries)))
    if declared != len(entries):
        raise ValueError(f"synthetic_count_mismatch:{declared}!={len(entries)}")
    base_resolved = base.resolve()
    checked = 0
    if entries:
        if full_verify:
            indices: Iterable[int] = range(len(entries))
        else:
            step = max(1, len(entries) // max(1, spot_check))
            indices = range(0, len(entries), step)
        for idx in indices:
            entry = entries[idx]
            rel = str(entry["file"])
            path = base / rel
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(base_resolved):
                raise ValueError(f"missing_synthetic_crop:{rel}")
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            if actual != str(entry["sha256"]):
                raise ValueError(f"synthetic_crop_sha_mismatch:{rel}")
            checked += 1
    return len(entries), {
        "available": True,
        "count": len(entries),
        "checked_files": checked,
        "full_verify": bool(full_verify or checked == len(entries)),
        "seed": data.get("seed"),
        "manifest": str(manifest_path),
    }


def init_dev_cohort(
    out_dir: Path,
    *,
    validation_snapshots_dir: Path = ROOT / "corpus/snapshots",
) -> dict[str, Any]:
    """Initialize an isolated development cohort workspace disjoint from validation families."""
    val_snaps = load_archive(Path(validation_snapshots_dir), recursive=True)
    blocked = sorted(reserved_families(val_snaps))
    target = Path(out_dir)
    snaps_dir = target / "snapshots"
    unpacked_dir = target / "unpacked"
    snaps_dir.mkdir(parents=True, exist_ok=True)
    unpacked_dir.mkdir(parents=True, exist_ok=True)
    if not (snaps_dir / "SHA256SUMS").is_file():
        write_sha256sums(snaps_dir, recursive=True)
    policy = {
        "schema": "dev-cohort-policy/1",
        "cohort_for_snapshots": "train",
        "cohort_for_learning_bundle": "development",
        "validation_snapshots_dir": str(Path(validation_snapshots_dir).resolve()),
        "reserved_validation_families_count": len(blocked),
        "reserved_validation_families": blocked,
        "requirements": {
            "critic_v2": {
                "min_real_rows": 150,
                "min_families": 30,
                "min_n_eff": 30,
                "min_synthetic_rows": 5000,
                "note": "Kish DEFF caps n_eff <= num_families; aim for >= 30 disjoint families x >= 5 rows.",
            }
        },
        "commands": {
            "review_studio": f"python3 -B -m adapters.host.review --snapshots {snaps_dir} --unpacked {unpacked_dir} --port 8766",
            "check_gold": f"python3 -B -m tools.learning check-gold --train-snapshots {snaps_dir} --synthetic-dir learning/cache/synthetic",
            "export_bundle": f"python3 -B -m tools.learning export-dev-bundle --train-snapshots {snaps_dir} --synthetic-dir learning/cache/synthetic --out learning/datasets/critic_v2/dev-bundle",
        },
    }
    _atomic_write_json(target / COHORT_POLICY_FILE, policy)
    return {
        "schema": "dev-cohort-policy/1",
        "out_dir": str(target),
        "snapshots_dir": str(snaps_dir),
        "unpacked_dir": str(unpacked_dir),
        "reserved_validation_families_count": len(blocked),
        "policy_file": str(target / COHORT_POLICY_FILE),
    }


def _render_crop_png(text: str) -> bytes:
    im = Image.new("RGB", (CRITIC_IMAGE_WIDTH, CRITIC_IMAGE_HEIGHT), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    draw.text((8, 16), (text or "")[:24], fill=(20, 20, 20))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _family_split(family_id: str, *, seed: int = 20261224) -> str:
    bucket = int(hashlib.sha256(f"{seed}:{family_id}".encode()).hexdigest()[:8], 16) % 10_000
    return "train" if bucket < 8000 else "validation"


def _load_cached_source_page(
    src_path: Path,
    pno: int,
    page_cache: dict[tuple[Path, int], Image.Image] | None,
) -> Image.Image | None:
    cache_key = (src_path, pno)
    if page_cache is not None and cache_key in page_cache:
        return page_cache[cache_key]
    suffix = src_path.suffix.lower()
    if suffix in (".jpg", ".jpeg", ".png"):
        with Image.open(src_path) as im:
            rgb = im.convert("RGB")
    elif suffix == ".pdf":
        from adapters.ocr.engines import worker

        rgb = worker.rasterize(src_path, pno, dpi=200).convert("RGB")
    else:
        return None
    if page_cache is not None:
        if len(page_cache) >= 16:
            page_cache.pop(next(iter(page_cache)))
        page_cache[cache_key] = rgb
    return rgb


def _extract_real_crop_png(
    snap: dict[str, Any],
    unpacked_dir: Path | None,
    *,
    page_cache: dict[tuple[Path, int], Image.Image] | None = None,
) -> bytes | None:
    """Render a real bbox crop from source PDF/image in `unpacked_dir` when present."""
    if unpacked_dir is None or not unpacked_dir.is_dir():
        return None
    src_file = str((snap.get("provenance") or {}).get("source_file") or snap.get("source_file") or "").strip()
    if not src_file:
        return None
    src_path = unpacked_dir / src_file
    if not src_path.is_file():
        return None
    for pg in snap.get("pages") or ():
        pno = int(pg.get("page") or 1)
        w_mpt = float(pg.get("width_mpt") or 595000.0)
        h_mpt = float(pg.get("height_mpt") or 842000.0)
        for blk in pg.get("blocks") or ():
            bbox = blk.get("bbox")
            if not (isinstance(bbox, Sequence) and len(bbox) == 4):
                continue
            try:
                rgb = _load_cached_source_page(src_path, pno, page_cache)
                if rgb is None:
                    return None
                rw, rh = rgb.size
                x0 = max(0, min(rw - 1, int(round(float(bbox[0]) / max(1.0, w_mpt) * rw))))
                y0 = max(0, min(rh - 1, int(round(float(bbox[1]) / max(1.0, h_mpt) * rh))))
                x1 = max(x0 + 1, min(rw, int(round(float(bbox[2]) / max(1.0, w_mpt) * rw))))
                y1 = max(y0 + 1, min(rh, int(round(float(bbox[3]) / max(1.0, h_mpt) * rh))))
                crop = rgb.crop((x0, y0, x1, y1))
                cw, ch = crop.size
                if max(cw, ch) > 640:
                    scale = 640.0 / float(max(cw, ch))
                    crop = crop.resize(
                        (max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))), Image.Resampling.BILINEAR
                    )
                buf = io.BytesIO()
                crop.save(buf, format="PNG")
                return buf.getvalue()
            except Exception:
                return None
    return None


def _snapshot_first_text(snap: dict[str, Any]) -> str:
    for pg in snap.get("pages") or ():
        for blk in pg.get("blocks") or ():
            cand = str(blk.get("text") or "").strip()
            if cand:
                return cand
    return ""


def _build_bundle_entries(
    approved: Sequence[dict[str, Any]],
    *,
    originals_dir: Path,
    crops_dir: Path,
    unpacked_dir: Path | None,
    purpose: str,
    eff_processor: str,
    exp: float,
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    list[dict[str, Any]],
    dict[str, int],
    int,
]:
    origins: dict[str, dict[str, Any]] = {}
    records: dict[str, dict[str, Any]] = {}
    permissions: dict[str, dict[str, Any]] = {}
    validation_items: list[dict[str, Any]] = []
    visa_breakdown = {"human": 0, "model": 0}
    skipped_duplicates = 0
    page_cache: dict[tuple[Path, int], Image.Image] = {}
    for snap in approved:
        issue, fam = str(snap["snapshot_id"]), str(snap["family_id"])
        first_text = _snapshot_first_text(snap)
        crop_bytes = _extract_real_crop_png(snap, unpacked_dir, page_cache=page_cache) or _render_crop_png(
            first_text or issue
        )
        orig_sha = sha(crop_bytes)
        if orig_sha in origins and origins[orig_sha]["family"] != fam:
            skipped_duplicates += 1
            continue
        split = _family_split(fam)
        prov = snap.get("provenance") or {}
        raw_visa = prov.get("verification_visa")
        visa: dict[str, Any] = raw_visa if isinstance(raw_visa, dict) else {}
        verifier_kind = str(visa.get("verifier_kind") or ("human" if prov.get("human_verified") else "model"))
        verifier_id = str(visa.get("verifier_id") or prov.get("reviewer") or "").strip()
        visa_breakdown[verifier_kind] = visa_breakdown.get(verifier_kind, 0) + 1
        if orig_sha not in origins:
            orig_dir = originals_dir / orig_sha
            orig_dir.mkdir(parents=True, exist_ok=True)
            (orig_dir / "page.png").write_bytes(crop_bytes)
            (crops_dir / f"{orig_sha}.png").write_bytes(crop_bytes)
        basis_item = {"original": orig_sha, "crop_sha": orig_sha}
        origins[orig_sha] = {"cohort": "development", "family": fam, "split": split, "address": sha(basis_item)}
        label = {"text": first_text or issue}
        y1 = str(prov.get("local_ocr_text") or "").strip()
        y2 = str(prov.get("second_ocr_text") or "").strip()
        ctc_stats = prov.get("second_ocr_ctc_stats") if isinstance(prov.get("second_ocr_ctc_stats"), dict) else None
        is_err = (not bool(prov["local_ocr_agreed"])) if "local_ocr_agreed" in prov else False
        rec = {
            "purpose": purpose,
            "state": "fixed",
            "status": str(snap.get("status") or ("gold_verified" if verifier_kind == "human" else "silver")),
            "human_verified": bool(prov.get("human_verified") is True and verifier_kind == "human"),
            "author": "local-ocr/1",
            "reviewer": verifier_id,
            "verifier_kind": verifier_kind,
            "family": fam,
            "split": split,
            "basis": [basis_item],
            "target": basis_item,
            "label": label,
            "y1": y1,
            "y2": y2,
            "ctc_stats": ctc_stats,
            "is_error": is_err,
            "proof": sha([verifier_id, basis_item, [basis_item], label]),
        }
        records[issue] = rec
        permissions[sha([issue, purpose, eff_processor])] = {
            "grant_id": f"dev-grant:{issue}",
            "issuer": verifier_id,
            "scope": [issue, purpose, eff_processor],
            "record": sha(rec),
            "expires": exp,
        }
        if split == "validation":
            validation_items.append(
                {
                    "cohort": "development",
                    "family": fam,
                    "crop_sha": orig_sha,
                    "address": {"space": "dev-cohort", "rev": issue, "snap": issue, "part": "page:1", "ref": issue},
                    "label": first_text or issue,
                    "y1": y1,
                    "y2": y2,
                    "ctc_stats": ctc_stats,
                    "is_error": is_err,
                }
            )
    return origins, records, permissions, validation_items, visa_breakdown, skipped_duplicates


def _resolve_requested_branch(processor: str) -> tuple[str, str]:
    plugin = default_trainer_registry().require(processor)
    return plugin.spec.family_id, plugin.spec.processor


def export_dev_bundle(
    train_snapshots_dir: Path,
    synthetic_dir: Path,
    out_dir: Path,
    *,
    validation_snapshots_dir: Path = ROOT / "corpus/snapshots",
    unpacked_dir: Path | None = None,
    purpose: str = "general",
    processor: str = "critic_v2",
    expires_at: float | None = None,
    allow_model_verified_silver: bool = False,
    full_verify: bool = False,
) -> dict[str, Any]:
    """Export eligible disjoint train snapshots into a D15-compliant bundle.json."""
    branch_id, eff_processor = _resolve_requested_branch(processor)
    syn_count, syn_info = verify_synthetic_dir(synthetic_dir, full_verify=full_verify)
    readiness = evaluate_gold_training_readiness(
        validation_snapshots_dir,
        train_snapshots_dir=train_snapshots_dir,
        synthetic_count=syn_count,
        allow_model_verified_silver=allow_model_verified_silver,
    )
    branch_rep = next((b for b in readiness["branches"] if b["branch"] == branch_id), None)
    if branch_rep is None:
        raise ValueError(f"unsupported_readiness_branch:{branch_id}")
    if not branch_rep["ready"]:
        raise ValueError(f"{branch_id}_readiness_blocked:{','.join(branch_rep['reasons'])}")

    approved = load_approved_gold_for_training(
        train_snapshots_dir,
        validation_snapshots_dir=validation_snapshots_dir,
        allow_model_verified_silver=allow_model_verified_silver,
    )
    target = Path(out_dir)
    originals_dir = target / "originals"
    crops_dir = target / "crops"
    originals_dir.mkdir(parents=True, exist_ok=True)
    crops_dir.mkdir(parents=True, exist_ok=True)

    exp = float(expires_at if expires_at is not None else time.time() + 365 * 86_400)
    origins, records, permissions, validation_items, visa_breakdown, skipped_duplicates = _build_bundle_entries(
        approved,
        originals_dir=originals_dir,
        crops_dir=crops_dir,
        unpacked_dir=unpacked_dir,
        purpose=purpose,
        eff_processor=eff_processor,
        exp=exp,
    )

    bundle = {
        "v": 1,
        "origins": origins,
        "records": records,
        "permissions": permissions,
        "validation": validation_items,
        "originals_dir": "originals",
        "crops_dir": "crops",
        "synthetic_manifest": str((Path(synthetic_dir) / SYNTHETIC_MANIFEST).resolve()),
        "synthetic_count": syn_count,
        "visa_breakdown": visa_breakdown,
    }
    _atomic_write_json(target / "bundle.json", bundle)
    return {
        "schema": "dev-bundle/1",
        "bundle_dir": str(target),
        "processor": eff_processor,
        "real_records": len(records),
        "validation_records": len(validation_items),
        "skipped_duplicate_origins": skipped_duplicates,
        "visa_breakdown": visa_breakdown,
        "synthetic_count": syn_count,
        "synthetic_info": syn_info,
        "unique_families": len({r["family"] for r in records.values()}),
    }
