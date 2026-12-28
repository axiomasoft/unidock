"""First-class Confidence Calibrator plugin (GBDT + Beta/IVAP + Mondrian Cluster-LTT)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from tools.eval.calibration_metrics import adaptive_calibration_error, smooth_ece, weighted_nll
from tools.learning.calibrate import train_confidence_calibrator_contour_a
from tools.learning.contracts import EvalMetrics, ModelFamilySpec, TrainMetrics
from tools.learning.io_utils import sha256_bytes

CALIBRATOR_SPEC = ModelFamilySpec(
    family_id="calibration",
    display_name="Confidence Calibrator (GBDT + Beta/IVAP + Mondrian LTT)",
    processor="confidence-calibration",
    engine="cascade-cal",
    task="calibrate",
    operation="calibrate",
    output_type="calibration_bundle",
    infer_op="calibration",
    contour="A",
    required_artifacts=(
        "meta_scorer.json",
        "post_calibrator.json",
        "certificates.json",
        "artifact.sha256",
    ),
    optional_artifacts=("metrics.json", "cascade_calibration.json"),
    contract_memory_mib=128,
    contract_cpu_ms=5,
    contract_gpu=False,
    readiness_min_real=150,
    readiness_min_families=15,
    readiness_min_synthetic=0,
    readiness_min_n_eff=15,
    contract_stub=False,
    implementation_status="production_cpu",
    default_base_artifact="meta_scorer.json",
    dataset_storage_schema="schemas/learning/v1/datasets/calibration.json",
    dataset_storage_format="jsonl.gz",
    requires_image_crops=False,
)


def _normalize_certificates_object(raw: bytes) -> bytes:
    """Wrap certificate list into a JSON object compatible with runtime `ModelBundleLoader`."""
    parsed = json.loads(raw.decode("utf-8"))
    if isinstance(parsed, dict):
        return raw
    if not isinstance(parsed, list):
        raise ValueError("invalid_certificates_payload")
    strata = {str(c.get("stratum") or f"stratum_{idx}"): c for idx, c in enumerate(parsed) if isinstance(c, Mapping)}
    wrapped = {
        "schema": "calibration-certificates-bundle/1",
        "strata": strata,
        "certificates": parsed,
    }
    return (json.dumps(wrapped, sort_keys=True, indent=2) + "\n").encode("utf-8")


class ConfidenceCalibratorPlugin:
    """ModelFamilyPlugin implementation for Layer-2/3 confidence calibration & Mondrian LTT."""

    spec: ModelFamilySpec = CALIBRATOR_SPEC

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
        res = train_confidence_calibrator_contour_a(dataset_dir, out_dir)
        files = self.validate_artifacts(out_dir, strict=True)
        return TrainMetrics(
            model_family=self.spec.family_id,
            contour=self.spec.contour,
            sample_count=int(res["metrics"]["n_rows"]),
            primary_sha256=str(res["artifact_sha256"]),
            artifact_shas={k: sha256_bytes(v) for k, v in files.items()},
            metrics=dict(res["metrics"]),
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
        del threshold
        b_scores: list[float] = []
        t_scores: list[float] = []
        labels: list[int] = []
        fams: list[str] = []
        for idx, item in enumerate(validation_items):
            key = str(item.get("crop_sha") or item.get("id") or f"item_{idx}")
            y = 1 if int(item.get("is_correct", item.get("label", 0))) else 0
            b_ans = base_preds.get(key, [None, 0.0, "missing"])[0]
            t_ans = tuned_preds.get(key, [None, 0.0, "missing"])[0]
            b_scores.append(float(b_ans.get("score", 0.5)) if isinstance(b_ans, Mapping) else 0.5)
            t_scores.append(float(t_ans.get("score", 0.5)) if isinstance(t_ans, Mapping) else 0.5)
            labels.append(y)
            fams.append(str(item.get("family_id") or item.get("family") or f"f_{idx}"))
        base_ece = smooth_ece(b_scores, labels, family_ids=fams)
        tuned_ece = smooth_ece(t_scores, labels, family_ids=fams)
        tuned_ace = adaptive_calibration_error(t_scores, labels, family_ids=fams)
        tuned_nll = weighted_nll(t_scores, labels, family_ids=fams)
        admitted = tuned_ece <= base_ece + 1e-6
        return EvalMetrics(
            model_family=self.spec.family_id,
            validation_count=len(validation_items),
            admitted=admitted,
            metrics={
                "baseline_sm_ece": base_ece,
                "tuned_sm_ece": tuned_ece,
                "tuned_ace": tuned_ace,
                "tuned_nll": tuned_nll,
            },
            offloading={"admitted": admitted, "sm_ece_delta": round(tuned_ece - base_ece, 6)},
        )

    def validate_artifacts(self, artifact_dir: Path, *, strict: bool = False) -> dict[str, bytes]:
        del strict
        files: dict[str, bytes] = {}
        for fname in self.spec.required_artifacts:
            fpath = artifact_dir / fname
            if fpath.is_symlink() or not fpath.is_file():
                raise FileNotFoundError(f"missing_artifact:{fname}")
            raw = fpath.read_bytes()
            if fname == "certificates.json":
                raw = _normalize_certificates_object(raw)
            files[fname] = raw
        for opt in self.spec.optional_artifacts:
            fpath = artifact_dir / opt
            if fpath.is_file() and not fpath.is_symlink():
                files[opt] = fpath.read_bytes()
        # Verify scorer & calibrator payloads parse cleanly.
        from adapters.ocr.cascade.post_calibration import (
            BetaCalibrator,
            InductiveVennAbers,
            TreeEnsembleMetaScorer,
        )

        TreeEnsembleMetaScorer.from_dict(json.loads(files["meta_scorer.json"].decode("utf-8")))
        cal_doc = json.loads(files["post_calibrator.json"].decode("utf-8"))
        if cal_doc.get("kind") == "ivap" or "isotonic_p0" in cal_doc:
            InductiveVennAbers.from_dict(cal_doc)
        else:
            BetaCalibrator.from_dict(cal_doc)
        return files

    def collect_base_files(self, base_file: Path) -> dict[str, bytes]:
        files = {"meta_scorer.json": base_file.read_bytes()}
        for sib in ("post_calibrator.json", "certificates.json", "cascade_calibration.json"):
            p = base_file.parent / sib
            if p.is_file() and not p.is_symlink():
                raw = p.read_bytes()
                files[sib] = _normalize_certificates_object(raw) if sib == "certificates.json" else raw
        return files


__all__ = ["CALIBRATOR_SPEC", "ConfidenceCalibratorPlugin"]
