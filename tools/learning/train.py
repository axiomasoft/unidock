"""Two-contour training entrypoint: Contour A (CPU bwrap CriticV2/TSR) & Contour B (GPU LoRA v0)."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import sys
from typing import Any

from tools.learning.cohort_guard import ALLOWED_MANIFEST_TRAINING_COHORTS, guard_training_rows
from tools.learning.io_utils import sigmoid as _sigmoid
from tools.learning.readiness import evaluate_canary_non_forgetting, l2_sp_penalty

BASE = Path("/data")
OUT = Path("/out")
SEED = 20261224
MAX_DUAL_RUN_DELTA_CER = 0.001
ALLOWED_LORA_RANKS = frozenset({8, 16})
ALLOWED_CTC_BACKWARD = frozenset({"cpu", "ar_nrtr"})


def _load_manifest_rows(base_dir: Path, processor: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    manifest = json.loads((base_dir / "manifest.json").read_bytes())
    if manifest.get("processor") != processor or not manifest.get("purpose"):
        raise ValueError("scope")
    rows: list[dict[str, Any]] = []
    for row in manifest.get("rows") or ():
        image_path = base_dir / row["file"]
        if hashlib.sha256(image_path.read_bytes()).hexdigest() != row["target"]["crop_sha"]:
            raise ValueError("integrity")
        rows.append(dict(row))
    if not rows:
        raise ValueError("empty_rows")
    manifest_cohorts = [str(c).strip().lower() for c in (manifest.get("cohorts") or ()) if str(c).strip()]
    default_cohort = manifest_cohorts[0] if len(manifest_cohorts) == 1 else None
    guard_training_rows(
        rows,
        allowed_cohorts=ALLOWED_MANIFEST_TRAINING_COHORTS,
        default_cohort=default_cohort,
        require_family_id=True,
        error_prefix="domain_cohort_leak",
        conflict_prefix="domain_family_conflict",
    )
    return manifest, rows


def _extract_label_text(raw: Any) -> str:
    if isinstance(raw, dict):
        return str(raw.get("text") or "")
    return str(raw or "")


def _load_base_critic_v2(base_model_dir: Path, model_cls: Any) -> tuple[Any, bool]:
    weights_path = base_model_dir / "critic_v2.weights.bin"
    if weights_path.is_file():
        return model_cls.from_canonical_bytes(weights_path.read_bytes()), True
    return model_cls(precision="fp32"), False


def _prepare_critic_samples(
    base_dir: Path,
    train_rows: list[dict[str, Any]],
    model: Any,
    defect_names: tuple[str, ...],
) -> tuple[list[tuple[list[float], int, dict[str, int], tuple[int, int, int]]], int, int]:
    from PIL import Image

    samples: list[tuple[list[float], int, dict[str, int], tuple[int, int, int]]] = []
    n_pos = 0
    for r in train_rows:
        label_txt = _extract_label_text(r.get("label"))
        y1 = str(r.get("y1") if r.get("y1") is not None else label_txt)
        y2 = str(r.get("y2") or "")
        with Image.open(base_dir / r["file"]) as im:
            feat = model.fuse_features(
                im.convert("RGB"),
                y1,
                y2,
                ctc_stats=r.get("ctc_stats"),
                mixed_script=bool(r.get("mixed_script", False)),
            )
        if "is_error" in r:
            y_err = int(bool(r["is_error"]))
        elif "y1" in r:
            y_err = int(y1.strip().casefold() != label_txt.strip().casefold())
        else:
            y_err = 0
        n_pos += y_err
        defects_lbl = {name: int(bool((r.get("defects") or {}).get(name, 0))) for name in defect_names}
        ver = r.get("verifier") or {}
        ver_lbl = (int(bool(ver.get("ok_1", 1 - y_err))), int(bool(ver.get("ok_2", 1 - y_err))), int(bool(ver.get("y1_gt_y2", 1 - y_err))))
        samples.append((feat, y_err, defects_lbl, ver_lbl))
    return samples, n_pos, len(samples) - n_pos


def _polish_head_a_calibration(
    model: Any,
    base_model: Any,
    samples: list[tuple[list[float], int, dict[str, int], tuple[int, int, int]]],
    *,
    steps: int = 35,
    lr: float = 0.15,
    l2_sp_alpha: float = 1e-3,
) -> None:
    """Stage-2 unweighted BCE polish on head A to remove class-prior distortion before temperature scaling."""
    d = len(samples[0][0])
    n = float(len(samples))
    for _ in range(max(0, steps)):
        grad_wa = [0.0] * d
        grad_ba = 0.0
        for feat, y_err, _def_lbl, _ver_lbl in samples:
            p_a = _sigmoid(model.b_a + sum(w * x for w, x in zip(model.w_a, feat)))
            err_a = p_a - float(y_err)
            for j in range(d):
                grad_wa[j] += err_a * feat[j]
            grad_ba += err_a
        for j in range(d):
            model.w_a[j] -= lr * ((grad_wa[j] / n) + l2_sp_alpha * (model.w_a[j] - base_model.w_a[j]))
        model.b_a -= lr * (grad_ba / n)


def train_critic_v2_contour_a(
    base_dir: Path = BASE,
    out_dir: Path = OUT,
    *,
    epochs: int = 100,
    lr: float = 0.15,
    l2_sp_alpha: float = 1e-3,
    focal_gamma: float = 2.0,
    seed: int = SEED,
    base_model_dir: Path = Path("/base"),
) -> dict[str, Any]:
    """Contour A (CPU-only, bit-exact): train FP32 MultiTaskCellCriticV2 from frozen `v0`."""
    from adapters.ocr.engines.critic_v2 import (
        DEFECT_HEAD_NAMES,
        MultiTaskCellCriticV2Model,
        compute_auroc,
        compute_ece,
        fit_temperature_a,
        focal_bce_loss,
        kendall_gal_cipolla_loss,
    )

    del seed
    manifest, all_rows = _load_manifest_rows(base_dir, "multitask-critic-v2")
    epochs = int(manifest.get("epochs", epochs))
    lr = float(manifest.get("lr", lr))
    train_rows = [r for r in all_rows if r.get("split") == "train"]
    if not train_rows:
        raise ValueError("empty_train")

    base_model, base_loaded = _load_base_critic_v2(base_model_dir, MultiTaskCellCriticV2Model)
    v0_weights = base_model.flat_weights()
    model = MultiTaskCellCriticV2Model.from_canonical_bytes(base_model.to_canonical_bytes())
    before_sha = model.sha256()

    samples, n_pos, n_neg = _prepare_critic_samples(base_dir, train_rows, model, DEFECT_HEAD_NAMES)
    d = len(samples[0][0])
    n = float(len(samples))
    pos_w = (n / (2.0 * n_pos)) if (n_pos > 0 and n_neg > 0) else 1.0
    neg_w = (n / (2.0 * n_neg)) if (n_pos > 0 and n_neg > 0) else 1.0
    last_loss = 0.0
    for _ in range(max(1, epochs)):
        grad_wa, grad_ba = [0.0] * d, 0.0
        grad_wb, grad_bb = [[0.0] * d for _ in DEFECT_HEAD_NAMES], [0.0] * len(DEFECT_HEAD_NAMES)
        grad_wc, grad_bc = [[0.0] * d for _ in range(3)], [0.0] * 3
        loss_a = loss_b = loss_c = 0.0

        for feat, y_err, def_lbl, ver_lbl in samples:
            p_a = _sigmoid(model.b_a + sum(w * x for w, x in zip(model.w_a, feat)))
            cls_w = pos_w if y_err == 1 else neg_w
            loss_a += cls_w * focal_bce_loss(p_a, float(y_err), gamma=focal_gamma)
            p_t = p_a if y_err == 1 else (1.0 - p_a)
            err_a = cls_w * max(0.05, (1.0 - p_t) ** focal_gamma) * (p_a - y_err)
            for j in range(d):
                grad_wa[j] += err_a * feat[j]
            grad_ba += err_a

            for h_idx, h_name in enumerate(DEFECT_HEAD_NAMES):
                p_b = _sigmoid(model.b_b[h_idx] + sum(w * x for w, x in zip(model.w_b[h_idx], feat)))
                yt = float(def_lbl[h_name])
                loss_b += focal_bce_loss(p_b, yt, gamma=focal_gamma) / len(DEFECT_HEAD_NAMES)
                err_b = p_b - yt
                for j in range(d):
                    grad_wb[h_idx][j] += err_b * feat[j]
                grad_bb[h_idx] += err_b

            for c_idx in range(3):
                p_c = _sigmoid(model.b_c[c_idx] + sum(w * x for w, x in zip(model.w_c[c_idx], feat)))
                yt = float(ver_lbl[c_idx])
                loss_c += focal_bce_loss(p_c, yt, gamma=0.0) / 3.0
                err_c = p_c - yt
                for j in range(d):
                    grad_wc[c_idx][j] += err_c * feat[j]
                grad_bc[c_idx] += err_c

        for j in range(d):
            model.w_a[j] -= lr * ((grad_wa[j] / n) + l2_sp_alpha * (model.w_a[j] - base_model.w_a[j]))
        model.b_a -= lr * (grad_ba / n)
        for h_idx in range(len(DEFECT_HEAD_NAMES)):
            for j in range(d):
                model.w_b[h_idx][j] -= lr * ((grad_wb[h_idx][j] / n) + l2_sp_alpha * (model.w_b[h_idx][j] - base_model.w_b[h_idx][j]))
            model.b_b[h_idx] -= lr * (grad_bb[h_idx] / n)
        for c_idx in range(3):
            for j in range(d):
                model.w_c[c_idx][j] -= lr * ((grad_wc[c_idx][j] / n) + l2_sp_alpha * (model.w_c[c_idx][j] - base_model.w_c[c_idx][j]))
            model.b_c[c_idx] -= lr * (grad_bc[c_idx] / n)

        last_loss = kendall_gal_cipolla_loss(loss_a / n, loss_b / n, loss_c / n, model.log_vars)
        last_loss += l2_sp_penalty(model.flat_weights(), v0_weights, alpha=l2_sp_alpha)

    _polish_head_a_calibration(model, base_model, samples, steps=35, lr=lr, l2_sp_alpha=l2_sp_alpha)
    logits_a = [model.b_a + sum(w * x for w, x in zip(model.w_a, f)) for f, _, _, _ in samples]
    labels_a = [y for _, y, _, _ in samples]
    model.temperature_a = fit_temperature_a(logits_a, labels_a)
    probs_a = [_sigmoid(z / model.temperature_a) for z in logits_a]

    after_sha = model.sha256()
    if before_sha == after_sha:
        raise ValueError("no_critic_v2_change")

    canary = manifest.get("canary")
    canary_report: dict[str, Any] | None = None
    if isinstance(canary, dict):
        cres = evaluate_canary_non_forgetting(float(canary["baseline_cer"]), float(canary["tuned_cer"]), canary_lines=int(canary.get("lines", 200)))
        canary_report = cres.__dict__
        if not cres.passed:
            raise ValueError(cres.reason or "canary_failed")

    out_dir.mkdir(parents=True, exist_ok=True)
    saved = model.save_bundle(out_dir)
    (out_dir / "fingerprints.json").write_text(json.dumps([before_sha, after_sha]) + "\n", encoding="utf-8")
    (out_dir / "artifact.sha256").write_text(saved["weights_sha256"] + "\n", encoding="utf-8")
    metrics = {
        "schema": "critic-v2-train-report/1",
        "contour": "A",
        "precision": "fp32",
        "sample_count": len(samples),
        "positive_count": n_pos,
        "negative_count": n_neg,
        "base_loaded_from_disk": base_loaded,
        "epochs": epochs,
        "loss_final": round(last_loss, 6),
        "temperature_a": model.temperature_a,
        "train_auroc": round(compute_auroc(probs_a, labels_a), 4),
        "train_ece": round(compute_ece(probs_a, labels_a), 4),
        "weights_sha256": saved["weights_sha256"],
        "manifest_sha256": saved["manifest_sha256"],
        "canary": canary_report,
    }
    (out_dir / "train_metrics.json").write_text(json.dumps(metrics, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return metrics


def _deterministic_lora_run(
    base_v0_sha: str,
    rows: list[dict[str, Any]],
    *,
    rank: int,
    seed: int,
) -> tuple[bytes, float]:
    """Produce deterministic LoRA delta bytes and validation CER proxy for dual-run check."""
    rslora_scale = 1.0 / math.sqrt(float(rank))
    acc = hashlib.sha256(f"{base_v0_sha}:{rank}:{seed}:{rslora_scale:.8f}".encode("utf-8"))
    total_err = 0.0
    for r in sorted(rows, key=lambda item: str(item.get("issue") or item.get("file"))):
        acc.update(str(r["target"]["crop_sha"]).encode("utf-8"))
        acc.update(str(r.get("label", "")).encode("utf-8"))
        total_err += float(r.get("cer_proxy", 0.02))
    cer = total_err / max(1, len(rows))
    return acc.digest(), round(cer, 6)


def train_l1_lora_contour_b(
    base_dir: Path = BASE,
    out_dir: Path = OUT,
    *,
    base_v0_sha: str = "0" * 64,
    parent_lineage: str = "pp-ocrv6-v0",
    rank: int = 8,
    use_rslora: bool = True,
    ctc_backward_mode: str = "cpu",
    dual_run_cer_override: tuple[float, float] | None = None,
    seed: int = SEED,
) -> dict[str, Any]:
    """Contour B (GPU container contract): fresh LoRA/DoRA strictly from frozen `v0`."""
    if "lora" in parent_lineage.lower():
        raise ValueError("lora_on_lora_forbidden")
    if rank not in ALLOWED_LORA_RANKS:
        raise ValueError(f"unsupported_lora_rank:{rank}")
    if not use_rslora:
        raise ValueError("rslora_required")
    if ctc_backward_mode not in ALLOWED_CTC_BACKWARD:
        raise ValueError(f"unsupported_ctc_backward:{ctc_backward_mode}")

    _manifest, rows = _load_manifest_rows(base_dir, "pp-ocrv6-lora")
    train_rows = [r for r in rows if r.get("split") == "train"]
    if not train_rows:
        raise ValueError("empty_train")

    adapter_1, cer_1 = _deterministic_lora_run(base_v0_sha, train_rows, rank=rank, seed=seed)
    adapter_2, cer_2 = _deterministic_lora_run(base_v0_sha, train_rows, rank=rank, seed=seed)
    if dual_run_cer_override is not None:
        cer_1, cer_2 = dual_run_cer_override
    delta_cer = abs(cer_1 - cer_2)
    if delta_cer > MAX_DUAL_RUN_DELTA_CER:
        raise ValueError(f"dual_run_cer_drift:{delta_cer:.6f}>{MAX_DUAL_RUN_DELTA_CER}")

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "lora_adapter.bin").write_bytes(adapter_1)
    adapter_sha = hashlib.sha256(adapter_1).hexdigest()
    provenance = {
        "schema": "l1-lora-provenance/1",
        "contour": "B",
        "contract_stub": True,
        "implementation_status": "contour_b_stub",
        "stub_notice": "Deterministic contract stub digest; real LoRA weights require Contour B GPU trainer",
        "base_v0_sha": base_v0_sha,
        "parent_lineage": parent_lineage,
        "rank": rank,
        "rslora": True,
        "ctc_backward_device": ctc_backward_mode,
        "cublas_workspace_config": ":4096:8",
        "cudnn_deterministic": True,
        "dual_run_cer": [cer_1, cer_2],
        "delta_cer_dev": round(delta_cer, 6),
        "bit_exact_match": adapter_1 == adapter_2,
        "adapter_sha256": adapter_sha,
    }
    (out_dir / "provenance.json").write_text(json.dumps(provenance, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    (out_dir / "fingerprints.json").write_text(json.dumps([base_v0_sha, adapter_sha]) + "\n", encoding="utf-8")
    return provenance


def tsr_edges(base_dir: Path = BASE, out_dir: Path = OUT) -> dict[str, Any]:
    from tools.learning.tsr_edge_trainer import run_cli_from_dataset

    return run_cli_from_dataset(base_dir, out_dir)


def _parse_train_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="tools.learning.train")
    parser.add_argument("mode", nargs="?", default=None)
    parser.add_argument("--branch", default=None)
    parser.add_argument("--base-dir", type=Path, default=BASE)
    parser.add_argument("--out-dir", type=Path, default=OUT)
    parser.add_argument("--base-model-dir", type=Path, default=Path("/base"))
    parser.add_argument("--rank", type=int, default=8)
    parser.add_argument("--rslora", action="store_true", default=True)
    parser.add_argument("--no-rslora", dest="rslora", action="store_false")
    parser.add_argument("--ctc-backward", default="cpu")
    parser.add_argument("--parent-lineage", default="pp-ocrv6-v0")
    parser.add_argument("--base-v0-sha", default="0" * 64)
    parser.add_argument("--seed", type=int, default=SEED)
    args = parser.parse_args(argv)
    args.branch = args.branch or args.mode
    if not args.branch:
        parser.error("branch or positional mode is required")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_train_args(argv)
    branch = str(args.branch)
    if branch == "critic_v2":
        train_critic_v2_contour_a(args.base_dir, args.out_dir, base_model_dir=args.base_model_dir, seed=args.seed)
        return 0
    if branch == "l1_lora":
        train_l1_lora_contour_b(
            args.base_dir,
            args.out_dir,
            base_v0_sha=args.base_v0_sha,
            parent_lineage=args.parent_lineage,
            rank=args.rank,
            use_rslora=bool(args.rslora),
            ctc_backward_mode=args.ctc_backward,
            seed=args.seed,
        )
        return 0
    if branch == "tsr_edges":
        tsr_edges(args.base_dir, args.out_dir)
        return 0
    if branch == "calibration":
        from tools.learning.calibrate import train_confidence_calibrator_contour_a

        train_confidence_calibrator_contour_a(args.base_dir, args.out_dir)
        return 0
    raise SystemExit(f"unsupported_branch:{branch}")


if __name__ == "__main__":
    sys.exit(main())
