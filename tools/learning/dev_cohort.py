"""Reproducible synthetic crop generator and D15-isolated development cohort helpers."""

from __future__ import annotations

from collections.abc import Sequence
import hashlib
import io
import json
import os
from pathlib import Path
import time
from typing import Any

from PIL import Image, ImageDraw

from adapters.ocr.engines.critic_v2 import CRITIC_IMAGE_HEIGHT, CRITIC_IMAGE_WIDTH
from adapters.wire import sha
from tools.eval.snapshots import load_archive, reserved_families, write_sha256sums
from tools.learning.gold_dataset import (
    evaluate_gold_training_readiness,
    load_approved_gold_for_training,
)
from tools.learning.synthetic import SyntheticCellGenerator

ROOT = Path(__file__).resolve().parents[2]
SYNTHETIC_MANIFEST = "manifest.json"
COHORT_POLICY_FILE = "cohort-policy.json"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise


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
        if not dest.is_file() or hashlib.sha256(dest.read_bytes()).hexdigest() != digest:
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


def verify_synthetic_dir(synth_dir: Path, *, spot_check: int = 25) -> tuple[int, dict[str, Any]]:
    """Validate synthetic manifest and spot-check PNG SHA-256 digests."""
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
    if entries:
        step = max(1, len(entries) // max(1, spot_check))
        checked = 0
        for idx in range(0, len(entries), step):
            entry = entries[idx]
            rel = str(entry["file"])
            path = base / rel
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"missing_synthetic_crop:{rel}")
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            if actual != str(entry["sha256"]):
                raise ValueError(f"synthetic_crop_sha_mismatch:{rel}")
            checked += 1
    else:
        checked = 0
    return len(entries), {
        "available": True,
        "count": len(entries),
        "checked_files": checked,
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
            "check_gold": f"python3 -B -m tools.learning check-gold --train-snapshots {snaps_dir} --synthetic-dir target/learning/synthetic",
            "export_bundle": f"python3 -B -m tools.learning export-dev-bundle --train-snapshots {snaps_dir} --synthetic-dir target/learning/synthetic --out target/learning/dev-bundle",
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
    bucket = int(hashlib.sha256(f"{seed}:{family_id}".encode("utf-8")).hexdigest()[:8], 16) % 10_000
    return "train" if bucket < 8000 else "validation"


def _extract_real_crop_png(
    snap: dict[str, Any],
    unpacked_dir: Path | None,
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
                if src_path.suffix.lower() in (".jpg", ".jpeg", ".png"):
                    with Image.open(src_path) as im:
                        rgb = im.convert("RGB")
                elif src_path.suffix.lower() == ".pdf":
                    from adapters.ocr.engines import worker

                    rgb = worker.rasterize(src_path, pno, dpi=150).convert("RGB")
                else:
                    return None
                rw, rh = rgb.size
                x0 = max(0, min(rw - 1, int(round(float(bbox[0]) / max(1.0, w_mpt) * rw))))
                y0 = max(0, min(rh - 1, int(round(float(bbox[1]) / max(1.0, h_mpt) * rh))))
                x1 = max(x0 + 1, min(rw, int(round(float(bbox[2]) / max(1.0, w_mpt) * rw))))
                y1 = max(y0 + 1, min(rh, int(round(float(bbox[3]) / max(1.0, h_mpt) * rh))))
                crop = rgb.crop((x0, y0, x1, y1)).resize((CRITIC_IMAGE_WIDTH, CRITIC_IMAGE_HEIGHT), Image.Resampling.BILINEAR)
                buf = io.BytesIO()
                crop.save(buf, format="PNG")
                return buf.getvalue()
            except Exception:
                return None
    return None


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
) -> dict[str, Any]:
    """Export human-approved disjoint train snapshots into a D15-compliant bundle.json."""
    syn_count, syn_info = verify_synthetic_dir(synthetic_dir)
    readiness = evaluate_gold_training_readiness(
        validation_snapshots_dir,
        train_snapshots_dir=train_snapshots_dir,
        synthetic_count=syn_count,
    )
    branch_rep = next(b for b in readiness["branches"] if b["branch"] == "critic_v2")
    if not branch_rep["ready"]:
        raise ValueError(f"critic_v2_readiness_blocked:{','.join(branch_rep['reasons'])}")

    approved = load_approved_gold_for_training(
        train_snapshots_dir,
        validation_snapshots_dir=validation_snapshots_dir,
    )
    target = Path(out_dir)
    originals_dir = target / "originals"
    crops_dir = target / "crops"
    originals_dir.mkdir(parents=True, exist_ok=True)
    crops_dir.mkdir(parents=True, exist_ok=True)

    exp = float(expires_at if expires_at is not None else time.time() + 365 * 86_400)
    origins: dict[str, dict[str, Any]] = {}
    records: dict[str, dict[str, Any]] = {}
    permissions: dict[str, dict[str, Any]] = {}

    for snap in approved:
        issue = str(snap["snapshot_id"])
        fam = str(snap["family_id"])
        split = _family_split(fam)
        reviewer = str((snap.get("provenance") or {}).get("reviewer") or "").strip()
        first_text = ""
        for pg in snap.get("pages") or ():
            for blk in pg.get("blocks") or ():
                cand = str(blk.get("text") or "").strip()
                if cand:
                    first_text = cand
                    break
            if first_text:
                break
        crop_bytes = _extract_real_crop_png(snap, unpacked_dir) or _render_crop_png(first_text or issue)
        orig_sha = sha(crop_bytes)
        crop_sha = orig_sha
        orig_dir = originals_dir / orig_sha
        orig_dir.mkdir(parents=True, exist_ok=True)
        (orig_dir / "page.png").write_bytes(crop_bytes)
        (crops_dir / f"{crop_sha}.png").write_bytes(crop_bytes)

        basis_item = {"original": orig_sha, "crop_sha": crop_sha}
        origins[orig_sha] = {
            "cohort": "development",
            "family": fam,
            "split": split,
            "address": sha(basis_item),
        }
        label = {"text": first_text or issue}
        rec = {
            "purpose": purpose,
            "state": "fixed",
            "author": "local-ocr/1",
            "reviewer": reviewer,
            "family": fam,
            "split": split,
            "basis": [basis_item],
            "target": basis_item,
            "label": label,
            "proof": sha([reviewer, basis_item, [basis_item], label]),
        }
        records[issue] = rec
        perm_key = sha([issue, purpose, processor])
        permissions[perm_key] = {
            "grant_id": f"dev-grant:{issue}",
            "issuer": reviewer,
            "scope": [issue, purpose, processor],
            "record": sha(rec),
            "expires": exp,
        }

    bundle = {
        "v": 1,
        "origins": origins,
        "records": records,
        "permissions": permissions,
        "originals_dir": "originals",
        "crops_dir": "crops",
        "synthetic_manifest": str((Path(synthetic_dir) / SYNTHETIC_MANIFEST).resolve()),
        "synthetic_count": syn_count,
    }
    _atomic_write_json(target / "bundle.json", bundle)
    return {
        "schema": "dev-bundle/1",
        "bundle_dir": str(target),
        "real_records": len(records),
        "synthetic_count": syn_count,
        "synthetic_info": syn_info,
        "unique_families": len({r["family"] for r in records.values()}),
    }
