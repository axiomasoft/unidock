"""Typed `ModelFamilyPlugin` protocol unifying training, inference, evaluation, and packaging."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from tools.learning.contracts import EvalMetrics, ModelFamilySpec, TrainMetrics

__all__ = ["ModelFamilyPlugin"]


@runtime_checkable
class ModelFamilyPlugin(Protocol):
    """Contract implemented by every trainable model family registered in `TrainerRegistry`."""

    spec: ModelFamilySpec

    def train(
        self,
        dataset_dir: Path,
        out_dir: Path,
        *,
        base_model_dir: Path | None = None,
        hyperparams: Mapping[str, Any] | None = None,
        seed: int = 20261224,
    ) -> TrainMetrics:
        """Train model artifacts from `dataset_dir` into `out_dir`."""
        ...

    def infer(
        self,
        model_dir: Path,
        inputs_dir: Path,
        out_dir: Path,
    ) -> dict[str, Any]:
        """Run CPU inference for `model_dir` over `inputs_dir` and write `results.json` into `out_dir`."""
        ...

    def evaluate(
        self,
        validation_items: Sequence[Mapping[str, Any]],
        base_preds: Mapping[str, Any],
        tuned_preds: Mapping[str, Any],
        *,
        threshold: float = 0.85,
    ) -> EvalMetrics:
        """Evaluate baseline vs tuned predictions and return typed `EvalMetrics`."""
        ...

    def validate_artifacts(self, artifact_dir: Path, *, strict: bool = False) -> dict[str, bytes]:
        """Verify produced artifacts in `artifact_dir` and return `{filename: bytes}` for Registry."""
        ...

    def collect_base_files(self, base_file: Path) -> dict[str, bytes]:
        """Package a base `v0` model file into `{filename: bytes}` for initial Registry registration."""
        ...
