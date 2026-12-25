"""Content-verified separate weights storage for the estimates D12 module (zero regex)."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
import os
from pathlib import Path
from typing import Any

WEIGHTS_FILE = "classifier_weights.json"
MANIFEST_FILE = "weights_manifest.json"
WEIGHTS_SCHEMA = "estimates-weights/1"


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise


def save_classifier_weights(
    weights_dir: Path | str,
    classifier_weights: Mapping[str, Any],
) -> dict[str, Any]:
    """Atomically writes classifier weights and SHA-256 manifest outside core OCR weights."""
    folder = Path(weights_dir)
    folder.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(dict(classifier_weights), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    raw = payload.encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    manifest = {
        "schema": WEIGHTS_SCHEMA,
        "module_family": "estimates_domain",
        "file": WEIGHTS_FILE,
        "bytes": len(raw),
        "sha256": digest,
    }
    _atomic_write_bytes(folder / WEIGHTS_FILE, raw)
    manifest_raw = (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write_bytes(folder / MANIFEST_FILE, manifest_raw)
    return manifest


def load_classifier_weights(weights_dir: Path | str) -> dict[str, Any]:
    """Loads classifier weights only after verifying SHA-256 against `weights_manifest.json`."""
    folder = Path(weights_dir)
    manifest_path = folder / MANIFEST_FILE
    weights_path = folder / WEIGHTS_FILE
    if not manifest_path.is_file() or not weights_path.is_file():
        raise ValueError("weights_integrity_mismatch")
    if manifest_path.is_symlink() or weights_path.is_symlink():
        raise ValueError("weights_integrity_mismatch")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError("weights_integrity_mismatch") from exc
    if manifest.get("schema") != WEIGHTS_SCHEMA or manifest.get("file") != WEIGHTS_FILE:
        raise ValueError("weights_integrity_mismatch")
    raw = weights_path.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != manifest.get("sha256") or len(raw) != manifest.get("bytes"):
        raise ValueError("weights_integrity_mismatch")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("weights_integrity_mismatch")
    return data
