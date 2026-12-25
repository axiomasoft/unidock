"""Out-of-Git reference-snapshot/1 archive storage, SHA256SUMS, and D15 family split guards."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import jsonschema

_ROOT = Path(__file__).resolve().parents[2]
_SCHEMA_PATH = _ROOT / "schemas/eval/v1/reference-snapshot.json"
_VALIDATOR = jsonschema.Draft202012Validator(json.loads(_SCHEMA_PATH.read_bytes()))


def snapshot_archive_root() -> Path | None:
    raw = os.environ.get("FS_REFERENCE_SNAPSHOTS")
    if raw is None:
        return None
    if not raw or not os.path.isabs(raw):
        raise ValueError("FS_REFERENCE_SNAPSHOTS must be an absolute path")
    path = Path(raw)
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"invalid FS_REFERENCE_SNAPSHOTS directory: {path}")
    return path


def validate_snapshot(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    obj = json.loads(json.dumps(dict(snapshot), ensure_ascii=False))
    errors = list(_VALIDATOR.iter_errors(obj))
    if errors:
        raise ValueError(f"reference-snapshot/1 schema error: {errors[0].message}")
    return obj


def validate_family_splits(snapshots: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """Fail closed if any family_id appears in more than one D15 cohort."""
    seen: dict[str, str] = {}
    counts: dict[str, int] = {"train": 0, "validation": 0, "holdout": 0}
    for snap in snapshots:
        family = str(snap["family_id"])
        cohort = str(snap["cohort"])
        if cohort not in counts:
            raise ValueError(f"invalid_cohort:{cohort}")
        prev = seen.get(family)
        if prev is not None and prev != cohort:
            raise ValueError(f"family_split_leak:{family}:{prev}!={cohort}")
        seen[family] = cohort
        counts[cohort] += 1
    return counts


def reserved_families(snapshots: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """Returns families assigned to validation or holdout cohorts (must never enter training)."""
    items = list(snapshots)
    validate_family_splits(items)
    return frozenset(
        str(s["family_id"]) for s in items if s.get("cohort") in ("validation", "holdout")
    )


def _safe_snapshot_name(snapshot_id: str) -> str:
    if (
        not snapshot_id
        or "/" in snapshot_id
        or "\\" in snapshot_id
        or "\x00" in snapshot_id
        or snapshot_id in (".", "..")
        or ".." in Path(snapshot_id).parts
    ):
        raise ValueError(f"unsafe_snapshot_id:{snapshot_id}")
    return f"{snapshot_id}.json"


def write_sha256sums(directory: Path) -> Path:
    entries = []
    for path in sorted(directory.glob("*.json")):
        if path.is_symlink():
            raise ValueError(f"symlink not allowed in snapshot archive: {path}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        entries.append(f"{digest}  {path.name}")
    manifest = directory / "SHA256SUMS"
    manifest.write_text("\n".join(entries) + ("\n" if entries else ""), encoding="utf-8")
    return manifest


def verify_sha256sums(directory: Path) -> int:
    manifest = directory / "SHA256SUMS"
    if not manifest.is_file() or manifest.is_symlink():
        raise ValueError(f"missing SHA256SUMS in {directory}")
    listed: set[str] = set()
    root_resolved = directory.resolve()
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        expected, name = line.split("  ", 1)
        if "/" in name or "\\" in name or "\x00" in name or name in (".", "..") or ".." in Path(name).parts:
            raise ValueError(f"unsafe manifest path: {name}")
        target = directory / name
        if not target.is_file() or target.is_symlink() or target.resolve().parent != root_resolved:
            raise ValueError(f"missing snapshot file: {name}")
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f"snapshot SHA mismatch: {name}")
        listed.add(name)
    actual_jsons = {p.name for p in directory.glob("*.json")}
    if actual_jsons != listed:
        raise ValueError(f"snapshot manifest mismatch: {sorted(actual_jsons ^ listed)}")
    return len(listed)


def save_snapshot(directory: Path, snapshot: Mapping[str, Any], *, update_manifest: bool = True) -> Path:
    obj = validate_snapshot(snapshot)
    filename = _safe_snapshot_name(str(obj["snapshot_id"]))
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / filename
    if target.resolve().parent != directory.resolve():
        raise ValueError(f"snapshot path escapes directory: {obj['snapshot_id']}")
    target.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if update_manifest:
        write_sha256sums(directory)
    return target


def load_archive(directory: Path) -> list[dict[str, Any]]:
    verify_sha256sums(directory)
    snapshots = [
        validate_snapshot(json.loads(p.read_text(encoding="utf-8")))
        for p in sorted(directory.glob("*.json"))
    ]
    validate_family_splits(snapshots)
    return snapshots
