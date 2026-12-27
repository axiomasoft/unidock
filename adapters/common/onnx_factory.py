"""Single deterministic ONNX Runtime session factory and SHA256SUMS manifest verifier."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

DETERMINISTIC_ORT_CONFIG: dict[str, Any] = {
    "onnxruntime_version": "1.32.0",
    "use_deterministic_compute": True,
    "execution_mode": "ORT_SEQUENTIAL",
    "intra_op_num_threads": 1,
    "inter_op_num_threads": 1,
    "no_tf32": True,
    "graph_optimization_level": "ORT_ENABLE_EXTENDED",
    "network_mode": "none",
    "max_retries": 0,
}


def build_deterministic_session_options(ort_module: Any, *, log_severity_level: int | None = None) -> Any:
    """Configure an `onnxruntime` SessionOptions instance for deterministic CPU/GPU compute."""
    opts = ort_module.SessionOptions()
    opts.intra_op_num_threads = DETERMINISTIC_ORT_CONFIG["intra_op_num_threads"]
    opts.inter_op_num_threads = DETERMINISTIC_ORT_CONFIG["inter_op_num_threads"]
    if hasattr(ort_module, "ExecutionMode"):
        opts.execution_mode = getattr(ort_module.ExecutionMode, "ORT_SEQUENTIAL")
    if hasattr(ort_module, "GraphOptimizationLevel"):
        opts.graph_optimization_level = getattr(ort_module.GraphOptimizationLevel, "ORT_ENABLE_EXTENDED")
    if hasattr(opts, "use_deterministic_compute"):
        opts.use_deterministic_compute = True
    if log_severity_level is not None and hasattr(opts, "log_severity_level"):
        opts.log_severity_level = log_severity_level
    if hasattr(opts, "add_session_config_entry"):
        opts.add_session_config_entry("session.use_deterministic_compute", "1")
        opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
        opts.add_session_config_entry("session.disable_tf32", "1")
    return opts


def deterministic_provider_options(*, use_gpu: bool = False) -> list[tuple[str, dict[str, Any]] | str]:
    """Return pinned ExecutionProvider list with TF32 disabled for reproducible cross-ISA output."""
    if use_gpu:
        return [("CUDAExecutionProvider", {"use_tf32": 0, "cudnn_conv_use_max_workspace": 0}), "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]


def create_deterministic_session(
    ort_module: Any,
    onnx_path: Path | str,
    *,
    use_gpu: bool = False,
    log_severity_level: int | None = None,
) -> Any:
    """Create a deterministic `onnxruntime.InferenceSession` (single sanctioned call site)."""
    opts = build_deterministic_session_options(ort_module, log_severity_level=log_severity_level)
    providers = deterministic_provider_options(use_gpu=use_gpu)
    return ort_module.InferenceSession(str(onnx_path), sess_options=opts, providers=providers)


def verify_sha256sums_manifest(base_dir: Path, *, require_non_empty: bool = False) -> dict[str, str]:
    """Verify `SHA256SUMS` inside `base_dir` rejecting symlinks, path escapes, and digest mismatches."""
    base_resolved = base_dir.resolve()
    sums_path = base_dir / "SHA256SUMS"
    if not sums_path.is_file() or sums_path.is_symlink():
        raise FileNotFoundError(f"missing {sums_path}")
    verified: dict[str, str] = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw:
            continue
        if "  " not in raw:
            raise ValueError(f"malformed SHA256SUMS line in {base_dir}")
        expected, rel = raw.split("  ", 1)
        rel_path = Path(rel)
        if not rel or rel_path.is_absolute() or "\\" in rel or ".." in rel_path.parts:
            raise ValueError(f"unsafe manifest path: {rel}")
        target = base_dir / rel_path
        if target.is_symlink() or not target.is_file():
            raise ValueError(f"missing manifest file: {rel}")
        if not target.resolve().is_relative_to(base_resolved):
            raise ValueError(f"manifest path escape: {rel}")
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f"sha256 mismatch for {rel}: {actual} != {expected}")
        verified[rel] = actual
    if require_non_empty and not verified:
        raise ValueError(f"empty SHA256SUMS in {base_dir}")
    return verified


__all__ = [
    "DETERMINISTIC_ORT_CONFIG",
    "build_deterministic_session_options",
    "create_deterministic_session",
    "deterministic_provider_options",
    "verify_sha256sums_manifest",
]
