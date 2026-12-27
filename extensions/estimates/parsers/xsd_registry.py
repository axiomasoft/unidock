"""Offline XSD registry with fail-closed SHA256SUMS verification and tamper-safe cache (zero regex)."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

_DEFAULT_XSD_DIR = Path(__file__).resolve().parents[1] / "xsd"
_StatSig = tuple[int, int, int, int]
_XSD_CACHE: dict[tuple[str, str], tuple[dict[str, _StatSig], dict[str, Any]]] = {}


def _stat_sig(path: Path) -> _StatSig:
    st = path.stat()
    return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _cached_registry_if_intact(base: Path, cache_key: tuple[str, str]) -> dict[str, Any] | None:
    cached = _XSD_CACHE.get(cache_key)
    if cached is None:
        return None
    file_sigs, registry = cached
    for name, expected_sig in file_sigs.items():
        target = base / name
        if not target.is_file() or target.is_symlink() or _stat_sig(target) != expected_sig:
            return None
    return copy.deepcopy(registry)


def verify_xsd_registry(xsd_dir: Path | None = None) -> dict[str, Any]:
    """Verify every listed file in `SHA256SUMS` and return the parsed `registry.json`."""
    base = (xsd_dir or _DEFAULT_XSD_DIR).resolve()
    manifest_path = base / "SHA256SUMS"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise FileNotFoundError(f"missing XSD SHA256SUMS: {manifest_path}")
    manifest_raw = manifest_path.read_bytes()
    manifest_sha = hashlib.sha256(manifest_raw).hexdigest()
    cache_key = (str(base), manifest_sha)
    hit = _cached_registry_if_intact(base, cache_key)
    if hit is not None:
        return hit

    seen: set[str] = set()
    file_sigs: dict[str, _StatSig] = {}
    for line in manifest_raw.decode("utf-8").splitlines():
        if not line.strip():
            continue
        expected, name = line.split("  ", 1)
        target = base / name
        if not target.is_file() or target.is_symlink():
            raise ValueError(f"xsd_manifest_missing:{name}")
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f"xsd_manifest_sha_mismatch:{name}")
        seen.add(name)
        file_sigs[name] = _stat_sig(target)
    registry_path = base / "registry.json"
    if "registry.json" not in seen or not registry_path.is_file():
        raise ValueError("xsd_registry_unlisted")
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    _XSD_CACHE[cache_key] = (file_sigs, copy.deepcopy(registry))
    return registry


def lookup_xsd_profile(profile_id: str, xsd_dir: Path | None = None) -> dict[str, Any] | None:
    """Look up a verified offline XSD profile entry by id."""
    registry = verify_xsd_registry(xsd_dir)
    for entry in registry.get("profiles", []):
        if entry.get("id") == profile_id:
            return entry
    return None
