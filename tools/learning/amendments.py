"""Persistent tamper-evident journal and reviewed-amendment bundle loader (D15-safe)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path
import time
from typing import Any

from adapters.wire import require, sha

from .io_utils import atomic_write_json as _atomic_write_json
from .offload import ALLOWED_TRAINING_COHORTS, validate_training_cohort
from .registry import Version
from .selection import Authority, partition


class FileJournal:
    """Append-only SHA-256 hash-chained JSONL revocation journal."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def verify(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        prev = "0" * 64
        events: list[dict[str, Any]] = []
        for raw_line in self.path.read_text(encoding="utf-8").splitlines():
            if not raw_line.strip():
                continue
            entry = json.loads(raw_line)
            event = entry.get("event")
            digest = entry.get("digest")
            entry_prev = entry.get("prev")
            require(
                isinstance(event, dict)
                and entry_prev == prev
                and digest == sha([prev, event]),
                "journal integrity",
            )
            prev = digest
            events.append(event)
        return events

    def append(self, event: Mapping[str, Any]) -> dict[str, Any]:
        events = self.verify()
        prev = "0" * 64
        if self.path.exists():
            lines = [ln for ln in self.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                prev = json.loads(lines[-1])["digest"]
        payload = dict(event)
        digest = sha([prev, payload])
        line = json.dumps({"prev": prev, "event": payload, "digest": digest}, ensure_ascii=False, sort_keys=True)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        _ = events
        return payload

    def revoke(
        self,
        key: str,
        *,
        actor: str = "operator",
        grant_id: str | None = None,
        family: str | None = None,
    ) -> dict[str, Any]:
        event: dict[str, Any] = {"kind": "grant.revoked", "key": key, "actor": actor}
        if grant_id is not None:
            event["grant_id"] = grant_id
        if family is not None:
            event["family"] = family
        return self.append(event)


def load_amendment_bundle(
    bundle_dir: Path | str,
    *,
    journal: FileJournal | None = None,
    journal_path: Path | str | None = None,
    clock: Callable[[], float] = time.time,
) -> tuple[Authority, FileJournal, Callable[[Mapping[str, Any]], bytes], dict[str, Any]]:
    """Loads a reviewed-amendment bundle exported from PG19 `eligible_amendment` (fail-closed)."""
    root = Path(bundle_dir).resolve()
    manifest_path = root / "bundle.json"
    require(manifest_path.is_file() and not manifest_path.is_symlink(), "missing bundle.json")
    bundle = json.loads(manifest_path.read_text(encoding="utf-8"))
    require(bundle.get("v") == 1, "unsupported bundle version")

    origins: dict[str, dict[str, Any]] = dict(bundle.get("origins") or {})
    records: dict[str, dict[str, Any]] = dict(bundle.get("records") or {})
    permissions: dict[str, dict[str, Any]] = dict(bundle.get("permissions") or {})
    require(origins, "empty origins")

    # Enforce D15 cohort isolation on both training origins and validation items.
    validate_training_cohort(list(origins.values()))
    partition(origins)

    train_families = {o["family"] for o in origins.values() if o.get("split") == "train"}
    validation_items: list[dict[str, Any]] = list(bundle.get("validation") or [])
    if validation_items:
        validate_training_cohort(validation_items)
        for item in validation_items:
            require(
                item.get("cohort") in ALLOWED_TRAINING_COHORTS
                and item.get("family") not in train_families,
                "validation family overlap",
            )

    originals_dir = Path(bundle.get("originals_dir") or (root / "originals"))
    if not originals_dir.is_absolute():
        originals_dir = root / originals_dir
    crops_dir = Path(bundle.get("crops_dir") or (root / "crops"))
    if not crops_dir.is_absolute():
        crops_dir = root / crops_dir

    if journal is None:
        jpath = Path(journal_path) if journal_path is not None else (root / "journal.jsonl")
        journal = FileJournal(jpath)

    authority = Authority(
        records,
        permissions,
        origins,
        journal,
        originals_dir,
        cohorts=ALLOWED_TRAINING_COHORTS,
        clock=clock,
    )

    def resolve_crop(basis: Mapping[str, Any]) -> bytes:
        crop_sha = str(basis["crop_sha"])
        path = crops_dir / f"{crop_sha}.png"
        require(path.resolve() == path and path.is_file(), "missing crop")
        raw = path.read_bytes()
        require(sha(raw) == crop_sha, "crop")
        return raw

    meta = {
        "bundle_dir": str(root),
        "crops_dir": str(crops_dir),
        "originals_dir": str(originals_dir),
        "validation": validation_items,
        "cohorts": sorted({o["cohort"] for o in origins.values()}),
        "train_families": sorted(train_families),
    }
    return authority, journal, resolve_crop, meta


def load_workspace_state(workspace: Path | str) -> dict[str, Any]:
    state_path = Path(workspace) / "state.json"
    if not state_path.exists():
        return {
            "v": 1,
            "catalog_epoch": 1,
            "datasets": {},
            "catalog": {},
            "disabled_versions": [],
            "revoked_versions": [],
            "rollouts": {},
        }
    data = json.loads(state_path.read_text(encoding="utf-8"))
    require(data.get("v") == 1, "unsupported state version")
    return {
        "v": 1,
        "catalog_epoch": int(data.get("catalog_epoch", 1)),
        "datasets": dict(data.get("datasets") or {}),
        "catalog": dict(data.get("catalog") or {}),
        "disabled_versions": list(data.get("disabled_versions") or []),
        "revoked_versions": list(data.get("revoked_versions") or []),
        "rollouts": dict(data.get("rollouts") or {}),
    }


def save_workspace_state(workspace: Path | str, state: Mapping[str, Any]) -> Path:
    path = Path(workspace) / "state.json"
    _atomic_write_json(path, state)
    return path


def catalog_to_versions(catalog_raw: Mapping[str, Mapping[str, Any]]) -> dict[str, Version]:
    return {
        name: Version(
            engine=str(entry["engine"]),
            task=str(entry["task"]),
            version=str(entry["version"]),
        )
        for name, entry in catalog_raw.items()
    }


def versions_to_catalog(
    catalog: Mapping[str, Version],
    *,
    existing_raw: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    prev = existing_raw or {}
    for name, v in sorted(catalog.items()):
        entry: dict[str, Any] = {"engine": v.engine, "task": v.task, "version": v.version}
        old = prev.get(name)
        if (
            isinstance(old, Mapping)
            and old.get("engine") == v.engine
            and old.get("task") == v.task
            and old.get("version") == v.version
        ):
            for meta_key in ("status", "revoked", "disabled", "rolled_back_to"):
                if meta_key in old:
                    entry[meta_key] = old[meta_key]
        out[name] = entry
    return out
