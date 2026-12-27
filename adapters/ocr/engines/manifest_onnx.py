"""Shared fail-closed ONNX Runtime manifest loader with path-escape guard, SHA256SUMS, and locking."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import threading
from typing import Any

from adapters.common.onnx_factory import (
    create_deterministic_session,
    verify_sha256sums_manifest,
)


def _safe_under(base_dir: Path, rel_path: str | Path, *, label: str) -> Path:
    rel = Path(rel_path)
    raw = str(rel_path)
    if not raw or rel.is_absolute() or "\\" in raw or ".." in rel.parts:
        raise ValueError(f"unsafe_{label}_path:{raw}")
    base_resolved = base_dir.resolve()
    target = base_dir / rel
    if target.is_symlink():
        raise ValueError(f"symlink_{label}_forbidden:{raw}")
    resolved = target.resolve()
    if not resolved.is_relative_to(base_resolved):
        raise ValueError(f"{label}_path_escape:{raw}")
    return target


class ManifestOnnxRuntime:
    """Thread-safe fail-closed ONNX runtime backed by pinned `SHA256SUMS` and `manifest.json`."""

    def __init__(
        self,
        *,
        base_dir: Path,
        weights_dir: Path | None = None,
        ort_module: Any | None = None,
        use_gpu: bool = False,
        gap_prefix: str = "onnx",
    ) -> None:
        self.base_dir = Path(base_dir)
        self.weights_dir = Path(weights_dir) if weights_dir is not None else None
        self.ort_module = ort_module
        self.use_gpu = use_gpu
        self.gap_prefix = gap_prefix
        self.verified_manifests = verify_sha256sums_manifest(self.base_dir)
        manifest_path = _safe_under(self.base_dir, "manifest.json", label="manifest")
        self.manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self._lock = threading.Lock()
        self._sessions: dict[str, Any] = {}
        self._specs: dict[str, dict[str, Any]] = {}
        for rel in self.manifest["models"]:
            spec_path = _safe_under(self.base_dir, rel, label="model_spec")
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
            self._specs[str(spec["model_id"])] = spec

    def list_models(self) -> tuple[str, ...]:
        return tuple(sorted(self._specs.keys()))

    def model_spec(self, model_id: str) -> dict[str, Any]:
        return dict(self._specs[model_id])

    def _resolve_ort(self) -> Any | None:
        if self.ort_module is not None:
            return self.ort_module
        try:
            import onnxruntime  # type: ignore[import-not-found]
        except Exception:
            return None
        return onnxruntime

    def create_session(self, model_id: str) -> tuple[str, Any | None, str | None]:
        """Return `(status, session_or_none, gap_or_none)` after path & SHA-256 verification."""
        if model_id not in self._specs:
            raise KeyError(f"unknown {self.gap_prefix} model: {model_id}")
        spec = self._specs[model_id]
        ort = self._resolve_ort()
        if ort is None:
            return "ORT_UNAVAILABLE", None, f"{self.gap_prefix}_ort_unavailable"
        if self.weights_dir is None:
            return "WEIGHTS_UNAVAILABLE", None, f"{self.gap_prefix}_weights_unavailable"
        weights_meta = spec.get("weights") or {}
        filename = str(weights_meta.get("filename") or "")
        weights_path = _safe_under(self.weights_dir, filename, label="weights")
        if not weights_path.is_file():
            return "WEIGHTS_UNAVAILABLE", None, f"{self.gap_prefix}_weights_unavailable"
        expected_sha = weights_meta.get("sha256")
        if expected_sha is not None:
            actual_sha = hashlib.sha256(weights_path.read_bytes()).hexdigest()
            if actual_sha != str(expected_sha).lower():
                return "WEIGHTS_HASH_MISMATCH", None, f"{self.gap_prefix}_weights_hash_mismatch"
        with self._lock:
            session = self._sessions.get(model_id)
            if session is None:
                session = create_deterministic_session(ort, weights_path, use_gpu=self.use_gpu)
                self._sessions[model_id] = session
        return "OK", session, None


__all__ = ["ManifestOnnxRuntime"]
