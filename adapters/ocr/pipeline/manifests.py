"""Offline manifest checksum verification for stitching/PSS engine configs."""

from __future__ import annotations

import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
STITCHING_ENGINES_DIR = ROOT / "engines/stitching"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_stitching_manifests(base_dir: Path = STITCHING_ENGINES_DIR) -> dict[str, str]:
    """Verify `engines/stitching/SHA256SUMS` against manifest files on disk."""
    sums_path = base_dir / "SHA256SUMS"
    if not sums_path.is_file() or sums_path.is_symlink():
        raise FileNotFoundError(f"missing {sums_path}")
    verified: dict[str, str] = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw:
            continue
        expected, rel = raw.split("  ", 1)
        target = base_dir / rel
        if not target.is_file() or target.is_symlink():
            raise ValueError(f"missing manifest file: {rel}")
        actual = _sha256_file(target)
        if actual != expected:
            raise ValueError(f"sha256 mismatch for {rel}: {actual} != {expected}")
        verified[rel] = actual
    if not verified:
        raise ValueError("empty stitching SHA256SUMS")
    return verified
