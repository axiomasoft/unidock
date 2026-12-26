"""Synthetic-only Contour A (CPU bwrap) trainer for tsr_edges, MultiTaskCellCriticV2, and cascade threshold."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
import hashlib
import json
import math
import os
from pathlib import Path
import random
import shutil
import time
from typing import Any

from PIL import Image

from adapters.ocr.engines.critic_v2 import (
    DEFECT_HEAD_NAMES,
    MultiTaskCellCriticV2Model,
    compute_auroc,
    compute_ece,
)
from ops.scratch import Scratch
from tools.eval.snapshots import load_archive, reserved_families
from tools.learning import isolate
from tools.learning.tsr_edge_trainer import EDGE_FEATURE_NAMES, train_tsr_weights_in_bwrap

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SYNTHETIC_DIR = ROOT / "target/learning/synthetic"
DEFAULT_VALIDATION_SNAPSHOTS = ROOT / "corpus/snapshots"
DEFAULT_ENV_DIR = ROOT / "target/learning/env"
DEFAULT_MODELS_DIR = ROOT / "target/learning/models"
DEFAULT_SEED = 20261224


def assert_disjoint_from_validation(
    train_families: Iterable[str],
    validation_snapshots_dir: Path = DEFAULT_VALIDATION_SNAPSHOTS,
) -> dict[str, Any]:
    """Fail-closed D15 guard ensuring zero family overlap with the validation snapshot archive."""
    val_snaps = load_archive(Path(validation_snapshots_dir), recursive=True)
    reserved = reserved_families(val_snaps)
    train_set = {str(f).strip() for f in train_families if str(f).strip()}
    overlap = sorted(train_set & reserved)
    if overlap:
        raise ValueError(f"validation_family_leak:{overlap[:10]}")
    return {
        "train_families": len(train_set),
        "reserved_validation_families": len(reserved),
        "overlap": 0,
    }


def _link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def build_synthetic_tsr_dataset(
    out_dir: Path,
    *,
    sample_count: int = 2400,
    n_families: int = 120,
    seed: int = DEFAULT_SEED,
    validation_snapshots_dir: Path = DEFAULT_VALIDATION_SNAPSHOTS,
) -> dict[str, Any]:
    """Generate deterministic 14-feature synthetic TSR edge dataset (strictly `cohort=synthetic`)."""
    rng = random.Random(seed)
    families = [f"syn_tsr_fam_{i:04d}" for i in range(n_families)]
    leak = assert_disjoint_from_validation(families, validation_snapshots_dir)

    archetype_specs: tuple[tuple[int, tuple[tuple[float, float], ...]], ...] = (
        (1, ((0.75, 1.0), (1.0, 1.0), (0.70, 0.99), (0.55, 0.95), (0.35, 0.85), (0.55, 0.98), (0.80, 1.0), (0.0, 0.0), (0.0, 0.04), (0.0, 0.12), (0.70, 1.0), (0.80, 1.0), (0.65, 1.0), (0.75, 1.0))),
        (1, ((0.0, 0.35), (0.0, 0.3), (0.45, 0.82), (0.35, 0.80), (0.45, 0.88), (0.22, 0.58), (0.52, 0.85), (1.0, 1.0), (0.0, 0.09), (0.10, 0.38), (0.45, 0.92), (0.60, 0.95), (0.40, 0.95), (0.40, 0.85))),
        (1, ((0.0, 0.0), (0.0, 0.0), (0.10, 0.42), (0.45, 0.92), (0.72, 0.99), (0.0, 0.12), (0.55, 0.92), (0.0, 0.0), (0.0, 0.05), (0.15, 0.48), (0.60, 0.98), (0.70, 1.0), (0.50, 1.0), (0.35, 0.78))),
        (0, ((0.0, 0.0), (0.0, 0.0), (0.05, 0.30), (0.05, 0.35), (0.0, 0.25), (0.0, 0.22), (0.05, 0.35), (0.0, 0.0), (0.32, 0.95), (0.55, 0.98), (0.0, 0.28), (0.0, 0.35), (0.05, 0.35), (0.0, 0.30))),
        (0, ((0.0, 0.22), (0.0, 0.25), (0.05, 0.38), (0.0, 0.25), (0.05, 0.32), (0.15, 0.48), (0.08, 0.36), (0.0, 0.4), (0.22, 0.78), (0.42, 0.90), (0.0, 0.30), (0.05, 0.40), (0.03, 0.24), (0.05, 0.35))),
        (0, ((0.0, 0.18), (0.0, 0.0), (0.15, 0.44), (0.12, 0.40), (0.15, 0.45), (0.05, 0.30), (0.18, 0.48), (0.0, 0.0), (0.18, 0.62), (0.38, 0.80), (0.05, 0.35), (0.15, 0.48), (0.12, 0.42), (0.12, 0.42))),
    )
    edges: list[dict[str, Any]] = []
    for i in range(sample_count):
        fam = families[i % n_families]
        archetype = i % len(archetype_specs)
        label, ranges = archetype_specs[archetype]
        feats = [rng.uniform(lo, hi) for lo, hi in ranges]
        if archetype == 1:
            feats[1] = float(rng.random() < 0.3)
        elif archetype == 4:
            feats[1] = float(rng.random() < 0.25)
            feats[7] = float(rng.random() < 0.4)
        assert len(feats) == len(EDGE_FEATURE_NAMES)
        edges.append({
            "family_id": fam,
            "cohort": "synthetic",
            "label": label,
            "features": [round(_clamp01(float(v)), 6) for v in feats],
        })

    out_dir.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps({"edges": edges}, sort_keys=True) + "\n").encode("utf-8")
    (out_dir / "samples.json").write_bytes(raw)
    manifest = {
        "schema": "tsr-edge-dataset/1",
        "cohort": "synthetic",
        "samples_file": "samples.json",
        "samples_sha256": hashlib.sha256(raw).hexdigest(),
        "sample_count": len(edges),
        "n_families": n_families,
        "epochs": 140,
        "seed": seed,
        "leak_check": leak,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return manifest


def _corrupt_text(text: str, defects: dict[str, int], rng: random.Random) -> str:
    if not text:
        return "0"
    if defects.get("comma_vs_dot") and "," in text:
        return text.replace(",", ".", 1)
    if defects.get("missing_minus") and text.startswith(("-", "−")):
        return text[1:]
    if defects.get("unit_confusion") and len(text) >= 2:
        return text[:-1] + "?"
    if rng.random() < 0.5 and len(text) >= 2:
        return text[:-1] + rng.choice(("1", "8", "0"))
    return text + "|"


def _synthesize_ctc_from_conf(w_min: float, w_mean: float) -> dict[str, float]:
    """Match CascadeRouter._collect_critic_scores word-confidence -> CTC proxy formula."""
    lo, mu = _clamp01(w_min), _clamp01(w_mean)
    p = max(1e-4, min(1.0 - 1e-4, mu))
    ent = -(p * math.log(p) + (1.0 - p) * math.log(1.0 - p)) * 2.0
    return {"min_margin": round(_clamp01(2.0 * lo - 1.0), 4), "mean_margin": round(_clamp01(2.0 * mu - 1.0), 4), "mean_entropy": round(ent, 4), "mean_confidence": round(mu, 4)}


def build_synthetic_critic_dataset(
    synthetic_dir: Path,
    out_dir: Path,
    *,
    train_families: int = 400,
    seed: int = DEFAULT_SEED,
    validation_snapshots_dir: Path = DEFAULT_VALIDATION_SNAPSHOTS,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Convert `synthetic-crops/1` into a `bwrap`-self-contained `multitask-critic-v2` dataset."""
    src_manifest = json.loads((synthetic_dir / "manifest.json").read_text(encoding="utf-8"))
    if src_manifest.get("schema") != "synthetic-crops/1":
        raise ValueError(f"unsupported_synthetic_schema:{src_manifest.get('schema')}")
    entries: list[dict[str, Any]] = list(src_manifest.get("entries") or ())
    if not entries:
        raise ValueError("empty_synthetic_entries")

    all_fams = sorted({str(e["family_id"]) for e in entries})
    leak = assert_disjoint_from_validation(all_fams, validation_snapshots_dir)
    train_fam_set = set(all_fams[: max(1, min(len(all_fams) - 1, train_families))])
    rng = random.Random(seed)

    out_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    val_rows: list[dict[str, Any]] = []
    for e in entries:
        fam = str(e["family_id"])
        split = "train" if fam in train_fam_set else "validation"
        rel = str(e["file"])
        src_img = synthetic_dir / rel
        dst_img = out_dir / rel
        _link_or_copy(src_img, dst_img)

        defects = {k: int(bool((e.get("defects") or {}).get(k, 0))) for k in DEFECT_HEAD_NAMES}
        ink_bleed = float(e.get("ink_bleed", 0.0))
        is_error = int(any(defects.values()))
        base_text = str(e.get("text") or "")
        if is_error:
            hard_overlap = rng.random() < 0.12
            y1 = _corrupt_text(base_text, defects, rng)
            if rng.random() < 0.40:
                y2 = ""
            else:
                y2 = base_text if rng.random() < 0.7 else _corrupt_text(base_text, defects, rng)
            if hard_overlap:
                w_mean = rng.uniform(0.68, 0.86)
                w_min = max(0.0, w_mean - rng.uniform(0.0, 0.12))
            else:
                w_mean = rng.uniform(0.25, 0.76)
                w_min = max(0.0, w_mean - rng.uniform(0.0, 0.18))
            ctc_stats = _synthesize_ctc_from_conf(w_min, w_mean)
            mixed_script = rng.random() < 0.25
        else:
            hard_overlap = rng.random() < 0.08
            y1 = base_text
            mode_roll = rng.random()
            if mode_roll < 0.50:
                y2 = ""  # Single-voice clean cell (matches real OCR cells without retry/2nd voice).
            elif mode_roll < 0.85:
                y2 = base_text
            else:
                y2 = base_text.replace("  ", " ").strip()
            if hard_overlap:
                w_mean = rng.uniform(0.62, 0.80)
                w_min = max(0.0, w_mean - rng.uniform(0.0, 0.10))
            else:
                w_mean = rng.uniform(0.76, 0.99)
                w_min = max(0.0, w_mean - rng.uniform(0.0, 0.08))
            ctc_stats = _synthesize_ctc_from_conf(w_min, w_mean)
            mixed_script = False

        row = {
            "issue": str(e["sample_id"]), "file": rel, "split": split, "family_id": fam,
            "cohort": "synthetic", "target": {"crop_sha": str(e["sha256"])},
            "y1": y1, "y2": y2, "label": base_text, "is_error": is_error, "ink_bleed": ink_bleed,
            "ctc_stats": ctc_stats, "mixed_script": mixed_script, "defects": defects,
            "verifier": {"ok_1": 1 - is_error, "ok_2": 1 if y2 == base_text else 0, "y1_gt_y2": 1 if y1 == base_text else 0},
        }
        rows.append(row)
        if split == "validation":
            val_rows.append(row)

    manifest = {
        "v": 1,
        "purpose": "general",
        "processor": "multitask-critic-v2",
        "cohorts": ["synthetic"],
        "train_count": len(rows) - len(val_rows),
        "val_count": len(val_rows),
        "train_families": len(train_fam_set),
        "val_families": len(all_fams) - len(train_fam_set),
        "epochs": 90,
        "lr": 0.35,
        "leak_check": leak,
        "rows": rows,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")
    return manifest, val_rows


def _eval_critic_on_val(
    model: MultiTaskCellCriticV2Model,
    dataset_dir: Path,
    val_rows: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    probs: list[float] = []
    confs: list[float] = []
    labels: list[int] = []
    latencies: list[float] = []
    for r in val_rows:
        with Image.open(dataset_dir / r["file"]) as im:
            rgb = im.convert("RGB")
            t0 = time.perf_counter_ns()
            pred = model.predict(
                rgb,
                str(r["y1"]),
                str(r["y2"]),
                ctc_stats=r["ctc_stats"],
                mixed_script=bool(r["mixed_script"]),
            )
            latencies.append((time.perf_counter_ns() - t0) / 1_000_000.0)
        probs.append(pred.p_err)
        confs.append(pred.confidence)
        labels.append(int(r["is_error"]))
    lat_sorted = sorted(latencies)
    p95 = lat_sorted[min(len(lat_sorted) - 1, int(len(lat_sorted) * 0.95))] if lat_sorted else 0.0
    return {
        "val_count": len(val_rows), "val_auroc": round(compute_auroc(probs, labels), 4),
        "val_ece": round(compute_ece(probs, labels), 4),
        "latency_ms_mean": round(sum(latencies) / max(1, len(latencies)), 4),
        "latency_ms_p95": round(p95, 4), "probs": probs, "confs": confs, "labels": labels,
    }


def calibrate_cascade_threshold(
    confs: Sequence[float],
    labels: Sequence[int],
    *,
    max_clean_escalation: float = 0.05,
) -> dict[str, Any]:
    """Sweep confidence threshold keeping false escalation on clean cells under target."""
    clean_confs = [c for c, y in zip(confs, labels) if y == 0]
    err_confs = [c for c, y in zip(confs, labels) if y == 1]
    best: dict[str, Any] | None = None
    for step in range(50, 99):
        thr = step / 100.0
        clean_esc = sum(1 for c in clean_confs if c < thr) / max(1, len(clean_confs))
        err_recall = sum(1 for c in err_confs if c < thr) / max(1, len(err_confs))
        if clean_esc <= max_clean_escalation:
            cand = {
                "threshold": round(thr, 2),
                "clean_escalation_rate": round(clean_esc, 4),
                "error_recall": round(err_recall, 4),
                "total_escalation_rate": round(
                    sum(1 for c in confs if c < thr) / max(1, len(confs)), 4
                ),
                "target_met": True,
            }
            if best is None or cand["error_recall"] > best["error_recall"] or (
                cand["error_recall"] == best["error_recall"] and cand["threshold"] > best["threshold"]
            ):
                best = cand
    if best is None:
        thr = 0.5
        best = {
            "threshold": thr,
            "clean_escalation_rate": round(sum(1 for c in clean_confs if c < thr) / max(1, len(clean_confs)), 4),
            "error_recall": round(sum(1 for c in err_confs if c < thr) / max(1, len(err_confs)), 4),
            "total_escalation_rate": round(sum(1 for c in confs if c < thr) / max(1, len(confs)), 4),
            "target_met": False,
        }
    return best


def train_all_synthetic(
    *,
    synthetic_dir: Path = DEFAULT_SYNTHETIC_DIR,
    models_dir: Path = DEFAULT_MODELS_DIR,
    validation_snapshots_dir: Path = DEFAULT_VALIDATION_SNAPSHOTS,
    env_dir: Path = DEFAULT_ENV_DIR,
) -> dict[str, Any]:
    """Run Contour A CPU `bwrap` dual-run training for `tsr_edges` and `MultiTaskCellCriticV2`."""
    tsr_out = models_dir / "tsr_edges"
    critic_out = models_dir / "critic_v2"
    tsr_out.mkdir(parents=True, exist_ok=True)
    critic_out.mkdir(parents=True, exist_ok=True)

    with Scratch() as tmp:
        work = Path(tmp)
        # 1) TSR 14-feature edge classifier + fusion weights (dual run in bwrap)
        tsr_ds = work / "tsr_ds"
        tsr_manifest = build_synthetic_tsr_dataset(tsr_ds, validation_snapshots_dir=validation_snapshots_dir)
        r1 = train_tsr_weights_in_bwrap(tsr_ds, work / "tsr_r1")
        r2 = train_tsr_weights_in_bwrap(tsr_ds, work / "tsr_r2")
        b1 = (work / "tsr_r1/tsr_edge_model.json").read_bytes()
        b2 = (work / "tsr_r2/tsr_edge_model.json").read_bytes()
        sha1 = hashlib.sha256(b1).hexdigest()
        sha2 = hashlib.sha256(b2).hexdigest()
        if sha1 != sha2:
            raise ValueError(f"tsr_non_deterministic:{sha1}!={sha2}")
        (tsr_out / "tsr_edge_model.json").write_bytes(b1)
        tsr_summary = {
            "schema": "synthetic-tsr-summary/1", "bit_exact": True, "sha256": sha1,
            "sample_count": tsr_manifest["sample_count"], "n_families": tsr_manifest["n_families"],
            "leak_check": tsr_manifest["leak_check"], "loss_before": r1["classifier"]["loss_before"],
            "loss_after": r1["classifier"]["loss_after"], "accuracy": r1["classifier"]["accuracy"],
            "fusion_weights": r1["fusion"]["weights"], "sandbox": r1.get("sandbox"),
        }
        (tsr_out / "summary.json").write_text(json.dumps(tsr_summary, sort_keys=True, indent=2) + "\n", encoding="utf-8")

        # 2) MultiTaskCellCriticV2 on 5000 synthetic crops (400 train / 100 val families, dual run in bwrap)
        critic_ds = work / "critic_ds"
        c_manifest, val_rows = build_synthetic_critic_dataset(
            synthetic_dir, critic_ds, validation_snapshots_dir=validation_snapshots_dir
        )
        c1_dir, c2_dir = work / "critic_r1", work / "critic_r2"
        res1 = isolate.isolated("train.py", "critic_v2", c1_dir, [(critic_ds, "/data")], timeout=360, env_dir=env_dir)
        res2 = isolate.isolated("train.py", "critic_v2", c2_dir, [(critic_ds, "/data")], timeout=360, env_dir=env_dir)
        w1 = (c1_dir / "critic_v2.weights.bin").read_bytes()
        w2 = (c2_dir / "critic_v2.weights.bin").read_bytes()
        cw1 = hashlib.sha256(w1).hexdigest()
        cw2 = hashlib.sha256(w2).hexdigest()
        if cw1 != cw2:
            raise ValueError(f"critic_v2_non_deterministic:{cw1}!={cw2}")
        for fname in ("critic_v2.weights.bin", "critic_v2.manifest.json", "train_metrics.json", "artifact.sha256"):
            shutil.copy2(c1_dir / fname, critic_out / fname)
        model = MultiTaskCellCriticV2Model.from_canonical_bytes(w1)
        val_eval = _eval_critic_on_val(model, critic_ds, val_rows)
        cal = calibrate_cascade_threshold(val_eval["confs"], val_eval["labels"])
        train_metrics = json.loads((c1_dir / "train_metrics.json").read_text(encoding="utf-8"))
        critic_summary = {
            "schema": "synthetic-critic-summary/1", "bit_exact": True, "weights_sha256": cw1,
            "train_count": c_manifest["train_count"], "val_count": c_manifest["val_count"],
            "train_families": c_manifest["train_families"], "val_families": c_manifest["val_families"],
            "leak_check": c_manifest["leak_check"], "train_metrics": train_metrics,
            "val_auroc": val_eval["val_auroc"], "val_ece": val_eval["val_ece"],
            "latency_ms_mean": val_eval["latency_ms_mean"], "latency_ms_p95": val_eval["latency_ms_p95"],
            "sandbox_run1": res1, "sandbox_run2": res2,
        }
        (critic_out / "summary.json").write_text(json.dumps(critic_summary, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        cal_doc = {
            "schema": "cascade-calibration/1", "cohort": "synthetic_validation_only",
            "critic_weights_sha256": cw1, "val_count": val_eval["val_count"],
            "val_auroc": val_eval["val_auroc"], "val_ece": val_eval["val_ece"], **cal,
        }
        (models_dir / "cascade_calibration.json").write_text(json.dumps(cal_doc, sort_keys=True, indent=2) + "\n", encoding="utf-8")

    return {"tsr_edges": tsr_summary, "critic_v2": critic_summary, "cascade_calibration": cal_doc}
