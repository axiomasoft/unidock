"""Contour B PP-OCRv6 LoRA contract plugin (explicitly declared contour_b_stub on CPU)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from tools.learning.contracts import EvalMetrics, ModelFamilySpec, TrainMetrics
from tools.learning.io_utils import sha256_bytes

L1_LORA_SPEC = ModelFamilySpec(
    family_id="l1_lora",
    display_name="PP-OCRv6 LoRA",
    processor="pp-ocrv6-lora",
    engine="pp-ocrv6",
    task="read",
    operation="read",
    output_type="lexeme",
    infer_op="pp_ocrv6_rec",
    contour="B",
    required_artifacts=("lora_adapter.bin", "provenance.json", "fingerprints.json"),
    optional_artifacts=(),
    contract_memory_mib=512,
    contract_cpu_ms=2500,
    contract_gpu=False,
    readiness_min_real=300,
    readiness_min_families=25,
    readiness_min_synthetic=0,
    readiness_min_n_eff=30,
    contract_stub=True,
    implementation_status="contour_b_stub",
    default_base_artifact="pp_ocrv6_rec_cyrillic.onnx",
    dataset_storage_schema="schemas/learning/v1/datasets/l1-lora.json",
    dataset_storage_format="tar.gz",
    requires_image_crops=True,
)


class PpOcrLoraPlugin:
    """Contour B GPU contract plugin for fresh LoRA/DoRA strictly from frozen `v0`."""

    spec: ModelFamilySpec = L1_LORA_SPEC

    def train(
        self,
        dataset_dir: Path,
        out_dir: Path,
        *,
        base_model_dir: Path | None = None,
        hyperparams: Mapping[str, Any] | None = None,
        seed: int = 20261224,
    ) -> TrainMetrics:
        from tools.learning.train import train_l1_lora_contour_b

        del base_model_dir
        hp = dict(hyperparams or {})
        prov = train_l1_lora_contour_b(
            dataset_dir,
            out_dir,
            base_v0_sha=str(hp.get("base_v0_sha", "0" * 64)),
            parent_lineage=str(hp.get("parent_lineage", "pp-ocrv6-v0")),
            rank=int(hp.get("rank", 8)),
            use_rslora=bool(hp.get("use_rslora", True)),
            ctc_backward_mode=str(hp.get("ctc_backward_mode", "cpu")),
            dual_run_cer_override=hp.get("dual_run_cer_override"),
            seed=seed,
        )
        files = self.validate_artifacts(out_dir, strict=True)
        return TrainMetrics(
            model_family=self.spec.family_id,
            contour=self.spec.contour,
            sample_count=int(hp.get("sample_count", 0)),
            primary_sha256=str(prov["adapter_sha256"]),
            artifact_shas={k: sha256_bytes(v) for k, v in files.items()},
            metrics=prov,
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
        b_reps, b_ok, b_wa, _b_det = evaluate_predictions("l1_lora", items, base_preds, threshold=threshold)
        t_reps, t_ok, t_wa, t_det = evaluate_predictions("l1_lora", items, tuned_preds, threshold=threshold)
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
            metrics={"baseline_correct": b_ok, "tuned_correct": t_ok, "contract_stub": True},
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
        if strict:
            prov = json.loads(files["provenance.json"].decode("utf-8"))
            if prov.get("schema") != "l1-lora-provenance/1":
                raise ValueError(f"invalid_lora_provenance:{prov.get('schema')}")
            if prov.get("adapter_sha256") != sha256_bytes(files["lora_adapter.bin"]):
                raise ValueError("lora_adapter_sha256_mismatch")
        return files

    def collect_base_files(self, base_file: Path) -> dict[str, bytes]:
        return {self.spec.default_base_artifact: base_file.read_bytes()}


__all__ = ["L1_LORA_SPEC", "PpOcrLoraPlugin"]
