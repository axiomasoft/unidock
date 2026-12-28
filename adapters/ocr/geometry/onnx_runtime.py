"""Deterministic `onnxruntime 1.32.0` session factory and pinned geometry model wrappers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.common.onnx_factory import (
    DETERMINISTIC_ORT_CONFIG,
    build_deterministic_session_options,
    create_deterministic_session,
    deterministic_provider_options,
    verify_sha256sums_manifest,
)
from adapters.ocr.engines.manifest_onnx import ManifestOnnxRuntime
from adapters.ocr.geometry.grid_mesh import DEWARP_CURVATURE_GATE, GridMesh, GridQuality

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
        self._runtime = ManifestOnnxRuntime(
            base_dir=base_dir,
            weights_dir=weights_dir,
            ort_module=ort_module,
            use_gpu=use_gpu,
            gap_prefix="geometry",
        )
        self.base_dir = self._runtime.base_dir
        self.weights_dir = self._runtime.weights_dir
        self.ort_module = ort_module
        self.use_gpu = use_gpu
        self.verified_manifests = self._runtime.verified_manifests
        self.manifest = self._runtime.manifest

    def list_models(self) -> tuple[str, ...]:
        return self._runtime.list_models()

    def create_session(self, model_id: str) -> GeometryModelResult:
        status, session, gap = self._runtime.create_session(model_id)
        return GeometryModelResult(model_id=model_id, status=status, output=session, gap=gap)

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


__all__ = [
    "DETERMINISTIC_ORT_CONFIG",
    "GEOMETRY_ENGINES_DIR",
    "GeometryModelResult",
    "GeometryOnnxRuntime",
    "ROOT",
    "build_deterministic_session_options",
    "create_deterministic_session",
    "deterministic_provider_options",
    "verify_geometry_manifests",
]
