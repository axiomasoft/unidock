"""Typed frozen contracts for the plugin-based ML training, evaluation, and promotion platform."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import jsonschema

ROOT = Path(__file__).resolve().parents[2]
_TRAINING_SPEC_SCHEMA_PATH = ROOT / "schemas/learning/v1/training-spec.json"
_TRAINING_SPEC_VALIDATOR = jsonschema.Draft202012Validator(json.loads(_TRAINING_SPEC_SCHEMA_PATH.read_bytes()))

__all__ = [
    "DatasetRef",
    "EvalMetrics",
    "GateReceipt",
    "ModelFamilySpec",
    "PromotionDecision",
    "TrainMetrics",
    "TrainingSpec",
    "validate_training_spec_dict",
]


def validate_training_spec_dict(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a raw mapping against pinned `schemas/learning/v1/training-spec.json`."""
    obj = dict(raw)
    errors = list(_TRAINING_SPEC_VALIDATOR.iter_errors(obj))
    if errors:
        raise ValueError(f"training-spec/1 schema error: {errors[0].message}")
    return obj


@dataclass(frozen=True)
class ModelFamilySpec:
    """Declarative specification for a registered trainable model family."""

    family_id: str
    display_name: str
    processor: str
    engine: str
    task: str
    operation: str
    output_type: str
    infer_op: str
    contour: Literal["A", "B"]
    required_artifacts: tuple[str, ...]
    optional_artifacts: tuple[str, ...] = ()
    contract_memory_mib: int = 128
    contract_cpu_ms: int = 5
    contract_gpu: bool = False
    readiness_min_real: int = 150
    readiness_min_families: int = 15
    readiness_min_synthetic: int = 0
    readiness_min_n_eff: int = 30
    contract_stub: bool = False
    implementation_status: str = "production_cpu"
    default_base_artifact: str = ""
    default_license: str = "Apache-2.0"
    dataset_storage_schema: str = ""
    dataset_storage_format: str = "directory"
    requires_image_crops: bool = True

    def to_registry_contract(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "input": "RGB8",
            "schema": 1,
            "output": self.output_type,
            "memory_mib": int(self.contract_memory_mib),
            "cpu_ms": int(self.contract_cpu_ms),
            "usd8": 0,
            "gpu": bool(self.contract_gpu),
        }

    def to_readiness_minimums(self) -> dict[str, int]:
        return {
            "min_real": int(self.readiness_min_real),
            "min_families": int(self.readiness_min_families),
            "min_synthetic": int(self.readiness_min_synthetic),
            "min_n_eff": int(self.readiness_min_n_eff),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "family_id": self.family_id,
            "display_name": self.display_name,
            "processor": self.processor,
            "engine": self.engine,
            "task": self.task,
            "operation": self.operation,
            "output_type": self.output_type,
            "infer_op": self.infer_op,
            "contour": self.contour,
            "required_artifacts": list(self.required_artifacts),
            "optional_artifacts": list(self.optional_artifacts),
            "contract": self.to_registry_contract(),
            "readiness": self.to_readiness_minimums(),
            "contract_stub": self.contract_stub,
            "implementation_status": self.implementation_status,
            "default_license": self.default_license,
            "storage": {
                "dataset_schema": self.dataset_storage_schema,
                "format": self.dataset_storage_format,
                "requires_image_crops": self.requires_image_crops,
            },
        }


@dataclass(frozen=True)
class DatasetRef:
    """Reference to an admitted amendment bundle or self-contained dataset directory."""

    bundle_dir: str | None = None
    dataset_sha: str | None = None
    dataset_dir: str | None = None
    purpose: str = "general"
    cohorts: tuple[str, ...] = ()
    allow_model_verified_silver: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "purpose": self.purpose,
            "allow_model_verified_silver": self.allow_model_verified_silver,
        }
        if self.bundle_dir is not None:
            out["bundle_dir"] = self.bundle_dir
        if self.dataset_sha is not None:
            out["dataset_sha"] = self.dataset_sha
        if self.dataset_dir is not None:
            out["dataset_dir"] = self.dataset_dir
        if self.cohorts:
            out["cohorts"] = list(self.cohorts)
        return out


@dataclass(frozen=True)
class TrainingSpec:
    """Validated declarative training & promotion experiment specification (`training-spec/1`)."""

    experiment_id: str
    model_family: str
    dataset: DatasetRef
    purpose: str = "general"
    seed: int = 20261224
    base_file: str | None = None
    base_version_key: str | None = None
    parent_lineage: str | None = None
    hyperparams: Mapping[str, Any] = field(default_factory=dict)
    contour: Literal["A", "B"] = "A"
    env_dir: str | None = None
    tess_dir: str | None = None
    allow_system_python: bool = False
    timeout_s: int = 360
    isolated: bool = True
    gates: Mapping[str, Any] = field(default_factory=dict)
    signing_key_path: str | None = None
    key_id: str | None = None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> TrainingSpec:
        obj = validate_training_spec_dict(raw)
        ds = obj["dataset"]
        base = obj.get("base_model") or {}
        exe = obj.get("execution") or {}
        att = obj.get("attestation") or {}
        contour_raw = str(exe.get("contour") or "A")
        contour: Literal["A", "B"] = "B" if contour_raw == "B" else "A"
        return cls(
            experiment_id=str(obj["experiment_id"]),
            model_family=str(obj["model_family"]),
            dataset=DatasetRef(
                bundle_dir=ds.get("bundle_dir"),
                dataset_sha=ds.get("dataset_sha"),
                dataset_dir=ds.get("dataset_dir"),
                purpose=str(ds.get("purpose") or obj.get("purpose") or "general"),
                cohorts=tuple(str(c) for c in (ds.get("cohorts") or ())),
                allow_model_verified_silver=bool(ds.get("allow_model_verified_silver", False)),
            ),
            purpose=str(obj.get("purpose") or ds.get("purpose") or "general"),
            seed=int(obj.get("seed", 20261224)),
            base_file=base.get("base_file"),
            base_version_key=base.get("base_version_key"),
            parent_lineage=base.get("parent_lineage"),
            hyperparams=dict(obj.get("hyperparams") or {}),
            contour=contour,
            env_dir=exe.get("env_dir"),
            tess_dir=exe.get("tess_dir"),
            allow_system_python=bool(exe.get("allow_system_python", False)),
            timeout_s=int(exe.get("timeout_s", 360)),
            isolated=bool(exe.get("isolated", True)),
            gates=dict(obj.get("gates") or {}),
            signing_key_path=att.get("signing_key_path"),
            key_id=att.get("key_id"),
        )

    @classmethod
    def from_json_file(cls, path: Path | str) -> TrainingSpec:
        src = Path(path)
        if src.is_symlink() or not src.is_file():
            raise ValueError(f"invalid_training_spec_file:{src}")
        return cls.from_dict(json.loads(src.read_text(encoding="utf-8")))

    def to_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "schema": "training-spec/1",
            "experiment_id": self.experiment_id,
            "model_family": self.model_family,
            "purpose": self.purpose,
            "seed": self.seed,
            "dataset": self.dataset.to_dict(),
            "hyperparams": dict(self.hyperparams),
            "execution": {
                "contour": self.contour,
                "env_dir": self.env_dir,
                "tess_dir": self.tess_dir,
                "allow_system_python": self.allow_system_python,
                "timeout_s": self.timeout_s,
                "isolated": self.isolated,
            },
            "gates": dict(self.gates),
        }
        if self.base_file or self.base_version_key or self.parent_lineage:
            doc["base_model"] = {
                "base_file": self.base_file,
                "base_version_key": self.base_version_key,
                "parent_lineage": self.parent_lineage,
            }
        if self.signing_key_path or self.key_id:
            doc["attestation"] = {
                "signing_key_path": self.signing_key_path,
                "key_id": self.key_id,
            }
        return doc

    def sha256(self) -> str:
        raw = json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class TrainMetrics:
    """Typed summary returned by any ModelFamilyPlugin.train() invocation."""

    model_family: str
    contour: str
    sample_count: int
    primary_sha256: str
    artifact_shas: dict[str, str] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    implementation_status: str = "production_cpu"
    contract_stub: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_family": self.model_family,
            "contour": self.contour,
            "sample_count": self.sample_count,
            "primary_sha256": self.primary_sha256,
            "artifact_shas": dict(self.artifact_shas),
            "metrics": dict(self.metrics),
            "implementation_status": self.implementation_status,
            "contract_stub": self.contract_stub,
        }


@dataclass(frozen=True)
class EvalMetrics:
    """Typed summary returned by any ModelFamilyPlugin.evaluate() invocation."""

    model_family: str
    validation_count: int
    admitted: bool
    metrics: dict[str, Any] = field(default_factory=dict)
    offloading: dict[str, Any] = field(default_factory=dict)
    details: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_family": self.model_family,
            "validation_count": self.validation_count,
            "admitted": self.admitted,
            "metrics": dict(self.metrics),
            "offloading": dict(self.offloading),
            "details": list(self.details),
        }


@dataclass(frozen=True)
class GateReceipt:
    """Explicit verification receipt emitted by a single PromotionGate."""

    gate_name: str
    passed: bool
    blocking: bool = True
    reasons: tuple[str, ...] = ()
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_name": self.gate_name,
            "passed": self.passed,
            "blocking": self.blocking,
            "reasons": list(self.reasons),
            "metrics": dict(self.metrics),
        }


@dataclass(frozen=True)
class PromotionDecision:
    """Aggregate outcome of running a PromotionGateChain and rollout transition."""

    promoted: bool
    stage: str
    model_family: str
    candidate_version: str | None
    active_version: str | None
    receipts: tuple[GateReceipt, ...] = ()
    blocking_reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "promoted": self.promoted,
            "stage": self.stage,
            "model_family": self.model_family,
            "candidate_version": self.candidate_version,
            "active_version": self.active_version,
            "receipts": [r.to_dict() for r in self.receipts],
            "blocking_reasons": list(self.blocking_reasons),
        }
