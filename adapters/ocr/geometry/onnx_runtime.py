"""Deterministic `onnxruntime 1.32.0` session factory and pinned geometry model wrappers."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any

from adapters.common.onnx_factory import (
    DETERMINISTIC_ORT_CONFIG,
    build_deterministic_session_options,
    create_deterministic_session,
    deterministic_provider_options,
    verify_sha256sums_manifest,
)
from adapters.ocr.geometry.dag import DEWARP_CURVATURE_GATE, GridMesh, GridQuality

ROOT = Path(__file__).resolve().parents[3]
GEOMETRY_ENGINES_DIR = ROOT / "engines/geometry"


@dataclass(frozen=True)
class GeometryModelResult:
    model_id: str
    status: str
    output: Any = None
    gap: str | None = None
    rolled_back: bool = False
    quality: GridQuality | None = None


def verify_geometry_manifests(base_dir: Path = GEOMETRY_ENGINES_DIR) -> dict[str, str]:
    """Verify `engines/geometry/SHA256SUMS` against manifest files on disk."""
    return verify_sha256sums_manifest(base_dir)


class GeometryOnnxRuntime:
    """Fail-closed offline wrapper around the 6 pinned geometry ONNX model manifests."""

    def __init__(
        self,
        *,
        base_dir: Path = GEOMETRY_ENGINES_DIR,
        weights_dir: Path | None = None,
        ort_module: Any | None = None,
        use_gpu: bool = False,
    ) -> None:
        self.base_dir = base_dir
        self.weights_dir = weights_dir
        self.ort_module = ort_module
        self.use_gpu = use_gpu
        self.verified_manifests = verify_geometry_manifests(base_dir)
        self.manifest = json.loads((base_dir / "manifest.json").read_text(encoding="utf-8"))
        self._sessions: dict[str, Any] = {}
        self._model_specs: dict[str, dict[str, Any]] = {}
        for rel in self.manifest["models"]:
            spec = json.loads((base_dir / rel).read_text(encoding="utf-8"))
            self._model_specs[spec["model_id"]] = spec

    def list_models(self) -> tuple[str, ...]:
        return tuple(sorted(self._model_specs.keys()))

    def _resolve_ort(self) -> Any | None:
        if self.ort_module is not None:
            return self.ort_module
        try:
            import onnxruntime  # type: ignore[import-not-found]
        except Exception:
            return None
        return onnxruntime

    def create_session(self, model_id: str) -> GeometryModelResult:
        if model_id not in self._model_specs:
            raise KeyError(f"unknown geometry model: {model_id}")
        spec = self._model_specs[model_id]
        ort = self._resolve_ort()
        if ort is None:
            return GeometryModelResult(
                model_id=model_id,
                status="ORT_UNAVAILABLE",
                gap="geometry_ort_unavailable",
            )
        if self.weights_dir is None:
            return GeometryModelResult(
                model_id=model_id,
                status="WEIGHTS_UNAVAILABLE",
                gap="geometry_weights_unavailable",
            )
        weights_path = self.weights_dir / spec["weights"]["filename"]
        if not weights_path.is_file():
            return GeometryModelResult(
                model_id=model_id,
                status="WEIGHTS_UNAVAILABLE",
                gap="geometry_weights_unavailable",
            )
        expected_sha = spec["weights"].get("sha256")
        if expected_sha is not None:
            actual_sha = hashlib.sha256(weights_path.read_bytes()).hexdigest()
            if actual_sha != expected_sha:
                return GeometryModelResult(
                    model_id=model_id,
                    status="WEIGHTS_HASH_MISMATCH",
                    gap="geometry_weights_hash_mismatch",
                )
        if model_id not in self._sessions:
            self._sessions[model_id] = create_deterministic_session(ort, weights_path, use_gpu=self.use_gpu)
        return GeometryModelResult(model_id=model_id, status="OK", output=self._sessions[model_id])

    def evaluate_uvdoc_mesh(
        self,
        mesh: GridMesh,
        *,
        straightness_ratio: float,
    ) -> GeometryModelResult:
        """Apply curvature activation gate and Jacobian/straightness auto-rollback to a UVDoc mesh."""
        curvature = mesh.median_relative_curvature()
        if curvature <= DEWARP_CURVATURE_GATE:
            return GeometryModelResult(
                model_id="uvdoc",
                status="SKIPPED_FLAT",
                output=None,
                rolled_back=False,
            )
        quality = mesh.validate_quality(straightness_ratio)
        if not quality.passed:
            return GeometryModelResult(
                model_id="uvdoc",
                status="ROLLED_BACK",
                output=None,
                gap="dewarp_rolled_back",
                rolled_back=True,
                quality=quality,
            )
        return GeometryModelResult(
            model_id="uvdoc",
            status="OK",
            output=mesh,
            rolled_back=False,
            quality=quality,
        )
