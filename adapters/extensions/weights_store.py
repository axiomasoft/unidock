"""Content-verified atomic external weights storage with tamper-safe in-memory caching."""

from __future__ import annotations

from collections.abc import Mapping
import copy
import hashlib
import json
import os
from pathlib import Path
from typing import Any

DEFAULT_WEIGHTS_FILE = "classifier_weights.json"
DEFAULT_MANIFEST_FILE = "weights_manifest.json"
DEFAULT_WEIGHTS_SCHEMA = "extension-weights/1"

_StatSig = tuple[int, int, int, int]
_CacheKey = tuple[str, str, str, str | None, str | None, _StatSig, _StatSig]
_WEIGHTS_CACHE: dict[_CacheKey, tuple[str, dict[str, Any]]] = {}
_WEIGHTS_BY_SHA: dict[str, dict[str, Any]] = {}


def clear_weights_cache() -> None:
    """Clears all cached external weights entries."""
    _WEIGHTS_CACHE.clear()
    _WEIGHTS_BY_SHA.clear()


def _stat_sig(path: Path) -> _StatSig:
    st = path.stat()
    return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def weights_stat_signature(
    weights_dir: Path | str,
    *,
    weights_file: str = DEFAULT_WEIGHTS_FILE,
    manifest_file: str = DEFAULT_MANIFEST_FILE,
) -> tuple[_StatSig, _StatSig] | None:
    """Returns tamper-sensitive stat signatures for manifest + weights, or None if invalid/missing."""
    folder = Path(weights_dir)
    manifest_path = folder / manifest_file
    weights_path = folder / weights_file
    if not manifest_path.is_file() or not weights_path.is_file():
        return None
    if manifest_path.is_symlink() or weights_path.is_symlink():
        return None
    return (_stat_sig(manifest_path), _stat_sig(weights_path))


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


def save_weights(
    weights_dir: Path | str,
    weights_payload: Mapping[str, Any],
    *,
    module_family: str,
    weights_file: str = DEFAULT_WEIGHTS_FILE,
    manifest_file: str = DEFAULT_MANIFEST_FILE,
    schema: str = DEFAULT_WEIGHTS_SCHEMA,
) -> dict[str, Any]:
    """Atomically writes weights JSON and SHA-256 manifest outside core model storage."""
    folder = Path(weights_dir)
    folder.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(dict(weights_payload), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    raw = payload.encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    manifest = {
        "schema": schema,
        "module_family": module_family,
        "file": weights_file,
        "bytes": len(raw),
        "sha256": digest,
    }
    _atomic_write_bytes(folder / weights_file, raw)
    manifest_raw = (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write_bytes(folder / manifest_file, manifest_raw)
    _WEIGHTS_BY_SHA[digest] = copy.deepcopy(dict(weights_payload))
    return manifest


def load_weights(
    weights_dir: Path | str,
    *,
    weights_file: str = DEFAULT_WEIGHTS_FILE,
    manifest_file: str = DEFAULT_MANIFEST_FILE,
    expected_schema: str | None = None,
    expected_family: str | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Loads external weights only after verifying SHA-256 against `weights_manifest.json`."""
    folder = Path(weights_dir)
    manifest_path = folder / manifest_file
    weights_path = folder / weights_file
    if not manifest_path.is_file() or not weights_path.is_file():
        raise ValueError("weights_integrity_mismatch")
    if manifest_path.is_symlink() or weights_path.is_symlink():
        raise ValueError("weights_integrity_mismatch")

    m_sig = _stat_sig(manifest_path)
    w_sig = _stat_sig(weights_path)
    cache_key: _CacheKey = (
        str(folder.resolve()),
        weights_file,
        manifest_file,
        expected_schema,
        expected_family,
        m_sig,
        w_sig,
    )
    if use_cache and cache_key in _WEIGHTS_CACHE:
        return copy.deepcopy(_WEIGHTS_CACHE[cache_key][1])

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError("weights_integrity_mismatch") from exc
    if not isinstance(manifest, Mapping):
        raise ValueError("weights_integrity_mismatch")
    if expected_schema is not None and manifest.get("schema") != expected_schema:
        raise ValueError("weights_integrity_mismatch")
    if expected_family is not None and manifest.get("module_family") != expected_family:
        raise ValueError("weights_integrity_mismatch")
    if manifest.get("file") != weights_file:
        raise ValueError("weights_integrity_mismatch")

    raw = weights_path.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != manifest.get("sha256") or len(raw) != manifest.get("bytes"):
        raise ValueError("weights_integrity_mismatch")
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise ValueError("weights_integrity_mismatch") from exc
    if not isinstance(data, dict):
        raise ValueError("weights_integrity_mismatch")

    if use_cache:
        _WEIGHTS_CACHE[cache_key] = (actual_sha, copy.deepcopy(data))
        _WEIGHTS_BY_SHA[actual_sha] = copy.deepcopy(data)
    return data


def get_cached_weights_by_sha(weights_sha: str) -> dict[str, Any] | None:
    """Returns a copy of previously verified weights indexed by content SHA-256."""
    entry = _WEIGHTS_BY_SHA.get(weights_sha)
    return copy.deepcopy(entry) if entry is not None else None
