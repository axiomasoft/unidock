"""Pure-Python CPU trainer for TSR 14-feature edge classifier & fusion weights in `bwrap`."""

from __future__ import annotations

from collections.abc import Sequence
import hashlib
import json
import math
from pathlib import Path
import random
import subprocess
import sys
import time
from typing import Any

EDGE_FEATURE_NAMES: tuple[str, ...] = (
    "p_vec",
    "vec_observed",
    "p_cv",
    "p_tsr",
    "p_ws",
    "ink_density",
    "continuity_ratio",
    "dashed_flag",
    "token_cut_ratio",
    "gap_ratio",
    "neighbor_support",
    "border_align",
    "norm_length",
    "channel_agreement",
)
ALLOWED_COHORTS = frozenset({"synthetic", "development"})
DEFAULT_SEED = 20261224


def _sigmoid(z: float) -> float:
    if z >= 35.0:
        return 1.0
    if z <= -35.0:
        return 0.0
    return 1.0 / (1.0 + math.exp(-z))


def _check_cohorts(rows: Sequence[dict[str, Any]]) -> dict[str, int]:
    """Enforce D15 cohort isolation (only `synthetic` and `development` permitted, zero family overlap)."""
    counts: dict[str, int] = {}
    family_cohorts: dict[str, set[str]] = {}
    for row in rows:
        cohort = str(row.get("cohort") or "").strip().lower()
        if cohort not in ALLOWED_COHORTS:
            raise ValueError(f"cohort_leak:{cohort or 'missing'}")
        fid = str(row.get("family_id") or "").strip()
        if fid:
            seen = family_cohorts.setdefault(fid, set())
            seen.add(cohort)
            if len(seen) > 1:
                raise ValueError(f"family_cohort_overlap:{fid}:{sorted(seen)}")
        counts[cohort] = counts.get(cohort, 0) + 1
    return counts


def _fingerprint_params(weights: Sequence[float], bias: float) -> str:
    payload = json.dumps({"weights": [round(float(w), 10) for w in weights], "bias": round(float(bias), 10)}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _bce_loss(samples: Sequence[tuple[Sequence[float], int]], weights: Sequence[float], bias: float, l2: float) -> float:
    if not samples:
        return 0.0
    total = 0.0
    for x, y in samples:
        z = bias + sum(w * xi for w, xi in zip(weights, x))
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
    rng = random.Random(seed)
    order = list(range(len(parsed)))
    n = float(len(parsed))

    for _ in range(max(1, epochs)):
        rng.shuffle(order)
        grad_w = [0.0] * n_feat
        grad_b = 0.0
        for idx in order:
            x, y = parsed[idx]
            z = bias + sum(w * xi for w, xi in zip(weights, x))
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
        1 for x, y in parsed
        if (1 if _sigmoid(bias + sum(w * xi for w, xi in zip(weights, x))) >= 0.5 else 0) == y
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
        "w_vec": 0.5, "w_cv": 0.4, "w_tsr": 0.3, "w_ws": 0.3,
        "bias": 0.3, "beta_tok": 0.25, "gamma_cont": 0.1,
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


def run_cli_from_dataset(dataset_dir: Path, out_dir: Path) -> dict[str, Any]:
    """Load `manifest.json` from `dataset_dir`, validate SHA-256 & cohorts, train, write outputs."""
    manifest_path = dataset_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    samples_rel = manifest.get("samples_file", "samples.json")
    samples_path = dataset_dir / samples_rel
    raw = samples_path.read_bytes()
    expected_sha = manifest.get("samples_sha256")
    if expected_sha and hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ValueError("samples_sha256_mismatch")
    payload = json.loads(raw.decode("utf-8"))
    edge_samples = payload["edges"] if isinstance(payload, dict) else payload
    clf = train_edge_classifier(edge_samples, epochs=int(manifest.get("epochs", 120)), seed=int(manifest.get("seed", DEFAULT_SEED)))
    fusion_rows = payload.get("fusion") if isinstance(payload, dict) else None
    fusion = calibrate_fusion_weights(fusion_rows) if fusion_rows else calibrate_fusion_weights(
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
    out_dir.mkdir(parents=True, exist_ok=True)
    model_doc = {
        "schema": "tsr-edge-model/1",
        "classifier": clf,
        "fusion": fusion,
    }
    (out_dir / "tsr_edge_model.json").write_text(json.dumps(model_doc, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    (out_dir / "fingerprints.json").write_text(json.dumps(clf["fingerprints"]) + "\n", encoding="utf-8")
    return model_doc


def train_tsr_weights_in_bwrap(
    dataset_dir: Path | str,
    out_dir: Path | str,
    *,
    python_bin: str = "/usr/bin/python3",
    timeout: int = 60,
) -> dict[str, Any]:
    """Execute CPU-only 14-feature edge classifier & fusion weight training inside `bwrap`."""
    ds_path = Path(dataset_dir).resolve()
    out_path = Path(out_dir).resolve()
    if not ds_path.is_dir():
        raise FileNotFoundError(f"missing dataset_dir: {ds_path}")
    # Pre-validate cohort isolation on the host side before spawning the sandbox.
    manifest = json.loads((ds_path / "manifest.json").read_text(encoding="utf-8"))
    payload = json.loads((ds_path / manifest.get("samples_file", "samples.json")).read_text(encoding="utf-8"))
    edge_samples = payload["edges"] if isinstance(payload, dict) else payload
    _check_cohorts(edge_samples)

    out_path.mkdir(parents=True, exist_ok=True, mode=0o700)
    script_path = Path(__file__).resolve()
    cmd = [
        "bwrap",
        "--unshare-all",
        "--cap-drop", "ALL",
        "--hostname", "sandbox",
        "--die-with-parent",
        "--new-session",
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--ro-bind", str(ds_path), "/data",
        "--bind", str(out_path), "/out",
        "--ro-bind", str(script_path), "/tsr_edge_trainer.py",
        "--chdir", "/out",
        python_bin, "-B", "/tsr_edge_trainer.py", "/data", "/out",
    ]
    env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "HOME": "/tmp",
        "CUDA_VISIBLE_DEVICES": "-1",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
    }
    start = time.monotonic()
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout, check=False)
    wall_s = round(time.monotonic() - start, 4)
    if proc.returncode != 0:
        raise RuntimeError(f"bwrap tsr trainer failed ({proc.returncode}): {proc.stderr[-600:]}")
    model_doc = json.loads((out_path / "tsr_edge_model.json").read_text(encoding="utf-8"))
    model_doc["sandbox"] = {
        "backend": "bwrap",
        "unshare_all": True,
        "cpu_only": True,
        "wall_s": wall_s,
    }
    return model_doc


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: tsr_edge_trainer.py <dataset_dir> <out_dir>")
    run_cli_from_dataset(Path(sys.argv[1]), Path(sys.argv[2]))
