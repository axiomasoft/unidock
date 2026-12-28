"""First-class MultiTaskCellCriticV2 plugin with real FiLM + Kendall-Gal-Cipolla gradients."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ocr.engines.critic_v2 import (
    MultiTaskCellCriticV2Model,
    compute_auroc,
    compute_ece,
    fit_temperature_a,
    kendall_gal_cipolla_loss,
)
from tools.learning.cohort_guard import ALLOWED_MANIFEST_TRAINING_COHORTS, guard_training_rows
from tools.learning.contracts import EvalMetrics, ModelFamilySpec, TrainMetrics
from tools.learning.io_utils import sha256_bytes, sigmoid
from tools.learning.readiness import evaluate_canary_non_forgetting, l2_sp_penalty
from tools.learning.trainers.critic_v2_optim import (
    compose_fused,
    extract_label_text,
    polish_head_a,
    prepare_samples,
    run_training_epochs,
)

CRITIC_V2_SPEC = ModelFamilySpec(
    family_id="critic_v2",
    display_name="MultiTaskCellCriticV2",
    processor="multitask-critic-v2",
    engine="multitask-critic",
    task="critic_v2",
    operation="critic_v2",
    output_type="critic_v2",
    infer_op="critic_v2",
    contour="A",
    required_artifacts=(
        "critic_v2.weights.bin",
        "critic_v2.manifest.json",
        "fingerprints.json",
        "artifact.sha256",
    ),
    optional_artifacts=("train_metrics.json",),
    contract_memory_mib=128,
    contract_cpu_ms=5,
    contract_gpu=False,
    readiness_min_real=150,
    readiness_min_families=15,
    readiness_min_synthetic=5000,
    readiness_min_n_eff=30,
    contract_stub=False,
    implementation_status="production_cpu",
    default_base_artifact="critic_v2.weights.bin",
    dataset_storage_schema="schemas/learning/v1/datasets/critic-v2.json",
    dataset_storage_format="tar.gz",
    requires_image_crops=True,
)


def load_critic_manifest_rows(
    base_dir: Path,
    processor: str = "multitask-critic-v2",
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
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


def _load_base_model(base_model_dir: Path) -> tuple[MultiTaskCellCriticV2Model, bool]:
    weights_path = base_model_dir / "critic_v2.weights.bin"
    if weights_path.is_file():
        return MultiTaskCellCriticV2Model.from_canonical_bytes(weights_path.read_bytes()), True
    return MultiTaskCellCriticV2Model(precision="fp32"), False


def _check_manifest_canary(manifest: Mapping[str, Any]) -> dict[str, Any] | None:
    canary = manifest.get("canary")
    if not isinstance(canary, dict):
        return None
    cres = evaluate_canary_non_forgetting(
        float(canary["baseline_cer"]),
        float(canary["tuned_cer"]),
        canary_lines=int(canary.get("lines", 200)),
    )
    if not cres.passed:
        raise ValueError(cres.reason or "canary_failed")
    return dict(cres.__dict__)


def train_critic_v2(
    base_dir: Path,
    out_dir: Path,
    *,
    epochs: int = 100,
    lr: float = 0.15,
    l2_sp_alpha: float = 1e-3,
    focal_gamma: float = 2.0,
    polish_steps: int = 35,
    seed: int = 20261224,
    base_model_dir: Path = Path("/base"),
) -> dict[str, Any]:
    """Contour A CPU bit-exact trainer for MultiTaskCellCriticV2 with FiLM + Kendall-Gal-Cipolla."""
    del seed
    manifest, all_rows = load_critic_manifest_rows(base_dir, CRITIC_V2_SPEC.processor)
    eff_epochs = int(manifest.get("epochs", epochs))
    eff_lr = float(manifest.get("lr", lr))
    train_rows = [r for r in all_rows if r.get("split") == "train"]
    if not train_rows:
        raise ValueError("empty_train")

    base_model, base_loaded = _load_base_model(base_model_dir)
    v0_weights = base_model.flat_weights()
    model = MultiTaskCellCriticV2Model.from_canonical_bytes(base_model.to_canonical_bytes())
    before_sha = model.sha256()

    samples, n_pos, n_neg = prepare_samples(base_dir, train_rows)
    n = float(len(samples))
    pos_w = (n / (2.0 * n_pos)) if (n_pos > 0 and n_neg > 0) else 1.0
    neg_w = (n / (2.0 * n_neg)) if (n_pos > 0 and n_neg > 0) else 1.0

    mean_losses = run_training_epochs(
        model,
        base_model,
        samples,
        epochs=eff_epochs,
        pos_w=pos_w,
        neg_w=neg_w,
        focal_gamma=focal_gamma,
        lr=eff_lr,
        l2_sp_alpha=l2_sp_alpha,
    )
    last_loss = kendall_gal_cipolla_loss(*mean_losses, model.log_vars)
    last_loss += l2_sp_penalty(model.flat_weights(), v0_weights, alpha=l2_sp_alpha)

    final_feats = [compose_fused(model, s) for s in samples]
    labels_a = [s.y_err for s in samples]
    polish_head_a(model, base_model, final_feats, labels_a, steps=polish_steps, lr=eff_lr, l2_sp_alpha=l2_sp_alpha)
    logits_a = [model.b_a + sum(w * x for w, x in zip(model.w_a, f, strict=False)) for f in final_feats]
    model.temperature_a = fit_temperature_a(logits_a, labels_a)
    probs_a = [sigmoid(z / model.temperature_a) for z in logits_a]

    after_sha = model.sha256()
    if before_sha == after_sha:
        raise ValueError("no_critic_v2_change")
    canary_report = _check_manifest_canary(manifest)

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
        "epochs": eff_epochs,
        "loss_final": round(last_loss, 6),
        "log_vars": [round(v, 6) for v in model.log_vars],
        "temperature_a": model.temperature_a,
        "train_auroc": round(compute_auroc(probs_a, labels_a), 4),
        "train_ece": round(compute_ece(probs_a, labels_a), 4),
        "weights_sha256": saved["weights_sha256"],
        "manifest_sha256": saved["manifest_sha256"],
        "canary": canary_report,
    }
    (out_dir / "train_metrics.json").write_text(json.dumps(metrics, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return metrics


class MultiTaskCellCriticV2Plugin:
    """ModelFamilyPlugin implementation for MultiTaskCellCriticV2."""

    spec: ModelFamilySpec = CRITIC_V2_SPEC

    def train(
        self,
        dataset_dir: Path,
        out_dir: Path,
        *,
        base_model_dir: Path | None = None,
        hyperparams: Mapping[str, Any] | None = None,
        seed: int = 20261224,
    ) -> TrainMetrics:
        hp = dict(hyperparams or {})
        raw = train_critic_v2(
            dataset_dir,
            out_dir,
            epochs=int(hp.get("epochs", 100)),
            lr=float(hp.get("lr", 0.15)),
            l2_sp_alpha=float(hp.get("l2_sp_alpha", 1e-3)),
            focal_gamma=float(hp.get("focal_gamma", 2.0)),
            polish_steps=int(hp.get("polish_steps", 35)),
            seed=seed,
            base_model_dir=base_model_dir or Path("/base"),
        )
        files = self.validate_artifacts(out_dir, strict=True)
        return TrainMetrics(
            model_family=self.spec.family_id,
            contour=self.spec.contour,
            sample_count=int(raw["sample_count"]),
            primary_sha256=str(raw["weights_sha256"]),
            artifact_shas={k: sha256_bytes(v) for k, v in files.items()},
            metrics=raw,
            implementation_status=self.spec.implementation_status,
            contract_stub=self.spec.contract_stub,
        )

    def infer(self, model_dir: Path, inputs_dir: Path, out_dir: Path) -> dict[str, Any]:
        from tools.learning.infer import run_infer_dir

        return run_infer_dir(self.spec.infer_op, model_dir=model_dir, inputs_dir=inputs_dir, out_dir=out_dir)

    def evaluate(
        self,
        validation_items: Sequence[Mapping[str, Any]],
        base_preds: Mapping[str, Any],
        tuned_preds: Mapping[str, Any],
        *,
        threshold: float = 0.85,
    ) -> EvalMetrics:
        from tools.learning.evaluate import evaluate_predictions
        from tools.learning.offload import measure_cascade_offloading

        items = [dict(x) for x in validation_items]
        b_reps, b_ok, b_wa, _b_det = evaluate_predictions("critic_v2", items, base_preds, threshold=threshold)
        t_reps, t_ok, t_wa, t_det = evaluate_predictions("critic_v2", items, tuned_preds, threshold=threshold)
        offload = measure_cascade_offloading(
            b_reps,
            t_reps,
            baseline_correct=b_ok,
            tuned_correct=t_ok,
            baseline_wrong_address=b_wa,
            tuned_wrong_address=t_wa,
        )
        return EvalMetrics(
            model_family=self.spec.family_id,
            validation_count=len(items),
            admitted=bool(offload["admitted"]),
            metrics={"baseline_correct": b_ok, "tuned_correct": t_ok},
            offloading=offload,
            details=tuple(t_det),
        )

    def validate_artifacts(self, artifact_dir: Path, *, strict: bool = False) -> dict[str, bytes]:
        files: dict[str, bytes] = {}
        for fname in self.spec.required_artifacts:
            fpath = artifact_dir / fname
            if fpath.is_symlink() or not fpath.is_file():
                raise FileNotFoundError(f"missing_artifact:{fname}")
            files[fname] = fpath.read_bytes()
        manifest = json.loads(files["critic_v2.manifest.json"].decode("utf-8"))
        if strict or (isinstance(manifest, dict) and "weights_sha256" in manifest):
            from tools.learning.infer import verify_and_load_critic_v2

            verify_and_load_critic_v2(artifact_dir)
        return files

    def collect_base_files(self, base_file: Path) -> dict[str, bytes]:
        raw = base_file.read_bytes()
        files = {"critic_v2.weights.bin": raw}
        sibling_manifest = base_file.parent / "critic_v2.manifest.json"
        if sibling_manifest.is_file() and not sibling_manifest.is_symlink():
            files["critic_v2.manifest.json"] = sibling_manifest.read_bytes()
        else:
            try:
                model = MultiTaskCellCriticV2Model.from_canonical_bytes(raw)
                files["critic_v2.manifest.json"] = (
                    json.dumps(model.metadata_dict(), sort_keys=True, indent=2) + "\n"
                ).encode("utf-8")
            except ValueError:
                pass
        return files


__all__ = [
    "CRITIC_V2_SPEC",
    "MultiTaskCellCriticV2Plugin",
    "extract_label_text",
    "load_critic_manifest_rows",
    "train_critic_v2",
]
