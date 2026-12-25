"""Offline XSD registry with fail-closed SHA256SUMS verification (zero regex)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

_DEFAULT_XSD_DIR = Path(__file__).resolve().parents[1] / "xsd"


def verify_xsd_registry(xsd_dir: Path | None = None) -> dict[str, Any]:
    """Verify every listed file in `SHA256SUMS` and return the parsed `registry.json`."""
    base = xsd_dir or _DEFAULT_XSD_DIR
    manifest_path = base / "SHA256SUMS"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"missing XSD SHA256SUMS: {manifest_path}")
    seen: set[str] = set()
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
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
    registry_path = base / "registry.json"
    if "registry.json" not in seen or not registry_path.is_file():
        raise ValueError("xsd_registry_unlisted")
    return json.loads(registry_path.read_text(encoding="utf-8"))


def lookup_xsd_profile(profile_id: str, xsd_dir: Path | None = None) -> dict[str, Any] | None:
    """Look up a verified offline XSD profile entry by id."""
    registry = verify_xsd_registry(xsd_dir)
    for entry in registry.get("profiles", []):
        if entry.get("id") == profile_id:
            return entry
    return None
