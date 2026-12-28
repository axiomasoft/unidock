"""First-class TSR 14-feature edge classifier & fusion weight plugin."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ocr.detection.channels.cv_lines import EDGE_FEATURE_NAMES
from tools.learning.contracts import EvalMetrics, ModelFamilySpec, TrainMetrics
from tools.learning.io_utils import sha256_bytes
from tools.learning.tsr_edge_trainer import run_cli_from_dataset

TSR_EDGES_SPEC = ModelFamilySpec(
    family_id="tsr_edges",
    display_name="TSR Edge Classifier + Fusion",
    processor="tsr-edge-classifier",
    engine="tsr-edge",
    task="tsr_edges",
    operation="tsr_edges",
    output_type="edge_weights",
    infer_op="tsr_edges",
    contour="A",
    required_artifacts=("tsr_edge_model.json", "fingerprints.json"),
    optional_artifacts=("summary.json",),
    contract_memory_mib=64,
    contract_cpu_ms=2,
    contract_gpu=False,
    readiness_min_real=50,
    readiness_min_families=10,
    readiness_min_synthetic=1000,
    readiness_min_n_eff=10,
    contract_stub=False,
    implementation_status="production_cpu",
    default_base_artifact="tsr_edge_model.json",
    dataset_storage_schema="schemas/learning/v1/datasets/tsr-edges.json",
    dataset_storage_format="jsonl.gz",
    requires_image_crops=False,
)


class TsrEdgePlugin:
    """ModelFamilyPlugin implementation for TSR 14-feature edge classifier & fusion weights."""

    spec: ModelFamilySpec = TSR_EDGES_SPEC

    def train(
        self,
        dataset_dir: Path,
        out_dir: Path,
        *,
        base_model_dir: Path | None = None,
        hyperparams: Mapping[str, Any] | None = None,
        seed: int = 20261224,
    ) -> TrainMetrics:
        del base_model_dir, hyperparams, seed
        model_doc = run_cli_from_dataset(dataset_dir, out_dir)
        files = self.validate_artifacts(out_dir, strict=True)
        clf = model_doc["classifier"]
        return TrainMetrics(
            model_family=self.spec.family_id,
            contour=self.spec.contour,
            sample_count=int(clf["sample_count"]),
            primary_sha256=sha256_bytes(files["tsr_edge_model.json"]),
            artifact_shas={k: sha256_bytes(v) for k, v in files.items()},
            metrics={
                "loss_before": clf["loss_before"],
                "loss_after": clf["loss_after"],
                "accuracy": clf["accuracy"],
                "fusion_weights": dict(model_doc["fusion"]["weights"]),
            },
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
        threshold: float = 0.5,
    ) -> EvalMetrics:
        del threshold
        base_ok = tuned_ok = 0
        details: list[dict[str, Any]] = []
        for idx, item in enumerate(validation_items):
            key = str(item.get("crop_sha") or item.get("id") or f"item_{idx}")
            y = 1 if int(item.get("label", 0)) else 0
            b_ans = base_preds.get(key, [None, 0.0, "missing"])[0]
            t_ans = tuned_preds.get(key, [None, 0.0, "missing"])[0]
            b_hit = isinstance(b_ans, Mapping) and int(b_ans.get("label", -1)) == y
            t_hit = isinstance(t_ans, Mapping) and int(t_ans.get("label", -1)) == y
            base_ok += int(b_hit)
            tuned_ok += int(t_hit)
            details.append({"id": key, "baseline_correct": b_hit, "tuned_correct": t_hit})
        total = max(1, len(validation_items))
        base_acc = base_ok / total
        tuned_acc = tuned_ok / total
        admitted = tuned_acc >= base_acc - 1e-12
        return EvalMetrics(
            model_family=self.spec.family_id,
            validation_count=len(validation_items),
            admitted=admitted,
            metrics={
                "baseline_accuracy": round(base_acc, 4),
                "tuned_accuracy": round(tuned_acc, 4),
                "accuracy_delta": round(tuned_acc - base_acc, 4),
            },
            offloading={"admitted": admitted, "accuracy_delta": round(tuned_acc - base_acc, 4)},
            details=tuple(details),
        )

    def validate_artifacts(self, artifact_dir: Path, *, strict: bool = False) -> dict[str, bytes]:
        del strict
        files: dict[str, bytes] = {}
        for fname in self.spec.required_artifacts:
            fpath = artifact_dir / fname
            if fpath.is_symlink() or not fpath.is_file():
                raise FileNotFoundError(f"missing_artifact:{fname}")
            files[fname] = fpath.read_bytes()
        doc = json.loads(files["tsr_edge_model.json"].decode("utf-8"))
        if doc.get("schema") != "tsr-edge-model/1":
            raise ValueError(f"invalid_tsr_schema:{doc.get('schema')}")
        weights = (doc.get("classifier") or {}).get("weights") or ()
        if len(weights) != len(EDGE_FEATURE_NAMES):
            raise ValueError(f"invalid_tsr_weight_count:{len(weights)}")
        return files

    def collect_base_files(self, base_file: Path) -> dict[str, bytes]:
        return {"tsr_edge_model.json": base_file.read_bytes()}


__all__ = ["TSR_EDGES_SPEC", "TsrEdgePlugin"]
