"""Pure-Python CPU trainer for TSR 14-feature edge classifier & fusion weights in `bwrap`."""

from __future__ import annotations

import hashlib
import json
import math
import random
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from adapters.ocr.detection.channels.cv_lines import EDGE_FEATURE_NAMES
from tools.learning.cohort_guard import ALLOWED_TRAINING_COHORTS, classify_dataset_admission, guard_training_rows
from tools.learning.io_utils import sigmoid as _sigmoid

ALLOWED_COHORTS = ALLOWED_TRAINING_COHORTS
DEFAULT_SEED = 20261224


def _check_cohorts(rows: Sequence[dict[str, Any]]) -> dict[str, int]:
    """Enforce D15 cohort isolation (only `synthetic` and `development` permitted, zero family overlap)."""
    return guard_training_rows(
        rows,
        allowed_cohorts=ALLOWED_COHORTS,
        require_family_id=False,
        error_prefix="cohort_leak",
        conflict_prefix="family_cohort_overlap",
    )


def _fingerprint_params(weights: Sequence[float], bias: float) -> str:
    payload = json.dumps(
        {"weights": [round(float(w), 10) for w in weights], "bias": round(float(bias), 10)}, sort_keys=True
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _bce_loss(
    samples: Sequence[tuple[Sequence[float], int]], weights: Sequence[float], bias: float, l2: float
) -> float:
    if not samples:
        return 0.0
    total = 0.0
    for x, y in samples:
        z = bias + sum(w * xi for w, xi in zip(weights, x, strict=False))
        p = min(1.0 - 1e-12, max(1e-12, _sigmoid(z)))
        total += -(y * math.log(p) + (1 - y) * math.log(1.0 - p))
    reg = 0.5 * l2 * sum(w * w for w in weights)
    return (total / len(samples)) + reg


def train_edge_classifier(
    samples: Sequence[dict[str, Any]],
    *,
    epochs: int = 120,
    lr: float = 0.25,
    l2: float = 1e-3,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Train deterministic L2-regularized logistic regression over the 14 TSR edge features."""
    if not samples:
        raise ValueError("empty_samples")
    cohort_counts = _check_cohorts(samples)
    parsed: list[tuple[tuple[float, ...], int]] = []
    for row in samples:
        feats = row["features"]
        if len(feats) != len(EDGE_FEATURE_NAMES):
            raise ValueError(f"expected_{len(EDGE_FEATURE_NAMES)}_features_got_{len(feats)}")
        label = 1 if int(row["label"]) else 0
        parsed.append((tuple(float(v) for v in feats), label))

    n_feat = len(EDGE_FEATURE_NAMES)
    weights = [0.0] * n_feat
    bias = 0.0
    before_fp = _fingerprint_params(weights, bias)
    loss_before = _bce_loss(parsed, weights, bias, l2)
    rng = random.Random(seed)  # noqa: S311  # deterministic training shuffle seed, non-crypto
    order = list(range(len(parsed)))
    n = float(len(parsed))

    for _ in range(max(1, epochs)):
        rng.shuffle(order)
        grad_w = [0.0] * n_feat
        grad_b = 0.0
        for idx in order:
            x, y = parsed[idx]
            z = bias + sum(w * xi for w, xi in zip(weights, x, strict=False))
            err = _sigmoid(z) - y
            for j in range(n_feat):
                grad_w[j] += err * x[j]
            grad_b += err
        for j in range(n_feat):
            weights[j] -= lr * ((grad_w[j] / n) + l2 * weights[j])
        bias -= lr * (grad_b / n)

    loss_after = _bce_loss(parsed, weights, bias, l2)
    after_fp = _fingerprint_params(weights, bias)
    if before_fp == after_fp:
        raise ValueError("no_edge_classifier_change")
    correct = sum(
        1
        for x, y in parsed
        if (1 if _sigmoid(bias + sum(w * xi for w, xi in zip(weights, x, strict=False))) >= 0.5 else 0) == y
    )
    return {
        "schema": "tsr-edge-classifier/1",
        "feature_names": list(EDGE_FEATURE_NAMES),
        "weights": [round(w, 8) for w in weights],
        "bias": round(bias, 8),
        "epochs": epochs,
        "lr": lr,
        "l2": l2,
        "seed": seed,
        "sample_count": len(parsed),
        "cohorts": cohort_counts,
        "loss_before": round(loss_before, 6),
        "loss_after": round(loss_after, 6),
        "accuracy": round(correct / len(parsed), 6),
        "fingerprints": [before_fp, after_fp],
    }


def _fusion_score_loss(examples: Sequence[dict[str, Any]], params: dict[str, float]) -> float:
    if not examples:
        return 0.0
    total = 0.0
    for ex in examples:
        z = params["bias"]
        if ex.get("vec_observed"):
            z += params["w_vec"] * (float(ex.get("p_vec", 0.0)) - 0.35)
        z += params["w_cv"] * (float(ex.get("p_cv", 0.0)) - 0.35)
        z += params["w_tsr"] * (float(ex.get("p_tsr", 0.0)) - 0.35)
        z += params["w_ws"] * (float(ex.get("p_ws", 0.0)) - 0.35)
        z -= params["beta_tok"] * float(ex.get("token_cut_ratio", 0.0))
        z += params["gamma_cont"] * float(ex.get("neighbor_support", 0.0))
        y = 1 if int(ex["label"]) else 0
        p = min(1.0 - 1e-12, max(1e-12, _sigmoid(z)))
        total += -(y * math.log(p) + (1 - y) * math.log(1.0 - p))
    return total / len(examples)


def calibrate_fusion_weights(
    grid_examples: Sequence[dict[str, Any]],
    *,
    rounds: int = 8,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Calibrate fusion weights via deterministic coordinate descent (`beta_tok in [6,8]`, `gamma_cont in [0.6,1]`)."""
    del seed
    if not grid_examples:
        raise ValueError("empty_grid_examples")
    cohort_counts = _check_cohorts(grid_examples)
    params: dict[str, float] = {
        "w_vec": 4.5,
        "w_cv": 2.6,
        "w_tsr": 2.2,
        "w_ws": 1.6,
        "bias": -1.2,
        "beta_tok": 7.0,
        "gamma_cont": 0.8,
    }
    bounds: dict[str, tuple[float, float]] = {
        "w_vec": (1.0, 8.0),
        "w_cv": (0.5, 6.0),
        "w_tsr": (0.5, 5.0),
        "w_ws": (0.2, 4.0),
        "bias": (-4.0, 2.0),
        "beta_tok": (6.0, 8.0),
        "gamma_cont": (0.6, 1.0),
    }
    steps: dict[str, float] = {
        "w_vec": 0.5,
        "w_cv": 0.4,
        "w_tsr": 0.3,
        "w_ws": 0.3,
        "bias": 0.3,
        "beta_tok": 0.25,
        "gamma_cont": 0.1,
    }
    loss_before = _fusion_score_loss(grid_examples, params)
    best_loss = loss_before
    for _ in range(max(1, rounds)):
        for key in ("w_vec", "w_cv", "w_tsr", "w_ws", "bias", "beta_tok", "gamma_cont"):
            lo, hi = bounds[key]
            step = steps[key]
            for delta in (-step, step):
                cand = max(lo, min(hi, params[key] + delta))
                if cand == params[key]:
                    continue
                trial = {**params, key: cand}
                loss = _fusion_score_loss(grid_examples, trial)
                if loss + 1e-9 < best_loss:
                    params = trial
                    best_loss = loss
            steps[key] *= 0.65
    return {
        "weights": {k: round(v, 6) for k, v in params.items()},
        "cohorts": cohort_counts,
        "loss_before": round(loss_before, 6),
        "loss_after": round(best_loss, 6),
    }


def _training_samples(
    dataset_dir: Path,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], str]:
    """Derive admission and both training inputs from the same verified payload."""
    manifest = json.loads((dataset_dir / "manifest.json").read_text(encoding="utf-8"))
    if "rows" in manifest:
        raise ValueError("tsr_manifest_rows")
    samples_path = dataset_dir / manifest.get("samples_file", "samples.json")
    if not samples_path.resolve().is_relative_to(dataset_dir.resolve()) or samples_path.is_symlink():
        raise ValueError("invalid_samples_path")
    raw = samples_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest.get("samples_sha256"):
        raise ValueError("samples_sha256_mismatch")
    payload = json.loads(raw)
    edges = payload["edges"] if isinstance(payload, dict) else payload
    fusion = payload.get("fusion") if isinstance(payload, dict) else None
    if not isinstance(edges, list) or not edges or (fusion is not None and not isinstance(fusion, list)):
        raise ValueError("invalid_tsr_samples")
    rows = [*edges, *(fusion or ())]
    _check_cohorts(rows)
    if "cohort" in manifest and any(row["cohort"] != manifest["cohort"] for row in rows):
        raise ValueError("training_cohort_mismatch")
    admission = classify_dataset_admission({**manifest, "rows": rows})
    for row in rows:
        if str(row["cohort"]).strip().lower() == "development" and row.get("status") not in ("silver", "gold_verified"):
            raise ValueError("unverified_training_row:missing_snapshot_status")
    training_edges = [row for row in edges if row.get("split", "train") == "train"]
    training_fusion = [row for row in fusion or () if row.get("split", "train") == "train"]
    if not training_edges or (fusion and not training_fusion):
        raise ValueError("empty_train")
    return manifest, training_edges, training_fusion, admission


def run_cli_from_dataset(dataset_dir: Path, out_dir: Path) -> dict[str, Any]:
    """Validate the actual edge and fusion samples before fitting either model."""
    manifest, edge_samples, fusion_rows, admission = _training_samples(dataset_dir)
    clf = train_edge_classifier(
        edge_samples, epochs=int(manifest.get("epochs", 120)), seed=int(manifest.get("seed", DEFAULT_SEED))
    )
    fusion = (
        calibrate_fusion_weights(fusion_rows)
        if fusion_rows
        else calibrate_fusion_weights(
            [
                {
                    "vec_observed": bool(s["features"][1] >= 0.5),
                    "p_vec": s["features"][0],
                    "p_cv": s["features"][2],
                    "p_tsr": s["features"][3],
                    "p_ws": s["features"][4],
                    "token_cut_ratio": s["features"][8],
                    "neighbor_support": s["features"][10],
                    "label": s["label"],
                    "cohort": s["cohort"],
                }
                for s in edge_samples
            ]
        )
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    model_doc = {
        "schema": "tsr-edge-model/1",
        "admission": admission,
        "classifier": clf,
        "fusion": fusion,
    }
    (out_dir / "tsr_edge_model.json").write_text(
        json.dumps(model_doc, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / "fingerprints.json").write_text(json.dumps(clf["fingerprints"]) + "\n", encoding="utf-8")
    return model_doc


def train_tsr_weights_in_bwrap(
    dataset_dir: Path | str,
    out_dir: Path | str,
    *,
    python_bin: str = "/usr/bin/python3",
    timeout: int = 60,
    env_dir: Path | None = None,
    allow_system_python: bool = False,
) -> dict[str, Any]:
    """Execute CPU-only 14-feature edge classifier & fusion weight training inside `bwrap`."""
    ds_path = Path(dataset_dir).resolve()
    out_path = Path(out_dir).resolve()
    if not ds_path.is_dir():
        raise FileNotFoundError(f"missing dataset_dir: {ds_path}")
    # Repeat validation inside the sandbox on the bytes actually used for training.
    _training_samples(ds_path)

    from tools.learning import isolate

    res = isolate.run_module(
        "tools.learning.tsr_edge_trainer",
        ["/data", "/out"],
        out_path,
        [(ds_path, "/data")],
        timeout=timeout,
        env_dir=env_dir,
        allow_system_python=allow_system_python,
    )
    del python_bin
    model_doc = json.loads((out_path / "tsr_edge_model.json").read_text(encoding="utf-8"))
    model_doc["sandbox"] = {
        "backend": "bwrap",
        "unshare_all": True,
        "cpu_only": True,
        "wall_s": res["wall_s"],
    }
    return model_doc


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: tsr_edge_trainer.py <dataset_dir> <out_dir>")
    run_cli_from_dataset(Path(sys.argv[1]), Path(sys.argv[2]))
