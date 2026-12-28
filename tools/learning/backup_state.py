"""State, anti-downgrade, cohort extraction, unlearning merge, and rollback helpers for learning backups."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .amendments import FileJournal
from .backup_archive import MANIFEST_SCHEMA_ID
from .io_utils import atomic_write_json

BACKUP_STATE_FILE = "backup-state.json"
RESTORE_AUDIT_FILE = "restore-audit.jsonl"
PRE_RESTORE_DIR = ".pre-restore-backups"


class DowngradeBlockedError(ValueError):
    """Raised when attempting to restore an older backup over newer target state."""


def parse_utc(ts: str) -> datetime:
    parsed = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def load_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def append_audit_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError("restore_audit_symlink_forbidden")
    line = (json.dumps(dict(record), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(path), flags, 0o600)
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


def read_target_state(learning_root: Path) -> dict[str, Any]:
    backup_state = load_json_dict(learning_root / BACKUP_STATE_FILE)
    ws_state = load_json_dict(learning_root / "ws-dev/state.json")
    new_ws_state = load_json_dict(learning_root / "workspace/state.json")
    root_state = load_json_dict(learning_root / "state.json")
    catalog_epoch = max(
        int(backup_state.get("catalog_epoch", 1)),
        int(ws_state.get("catalog_epoch", 1)),
        int(new_ws_state.get("catalog_epoch", 1)),
        int(root_state.get("catalog_epoch", 1)),
    )
    backup_epoch = int(backup_state.get("backup_epoch", 0))
    created_at = backup_state.get("created_at")
    revoked: set[str] = set()
    for src in (backup_state, ws_state, new_ws_state, root_state):
        for fam in src.get("revoked_families") or ():
            if isinstance(fam, str) and fam.strip():
                revoked.add(fam.strip())
    journal_paths = [
        learning_root / "dev-bundle/journal.jsonl",
        *sorted(learning_root.glob("datasets/*/dev-bundle/journal.jsonl")),
    ]
    for journal_path in journal_paths:
        if journal_path.is_file() and not journal_path.is_symlink():
            for ev in FileJournal(journal_path).verify():
                if ev.get("kind") == "grant.revoked" and isinstance(ev.get("family"), str) and ev["family"].strip():
                    revoked.add(ev["family"].strip())
    return {
        "has_state": bool(backup_state or ws_state or new_ws_state or root_state),
        "catalog_epoch": catalog_epoch,
        "backup_epoch": backup_epoch,
        "created_at": str(created_at) if created_at else None,
        "revoked_families": sorted(revoked),
    }


def check_anti_downgrade(
    target_state: Mapping[str, Any],
    manifest: Mapping[str, Any],
    *,
    allow_downgrade: bool,
) -> dict[str, Any]:
    if not target_state.get("has_state"):
        return {"downgrade": False, "overridden": False}
    t_cat = int(target_state["catalog_epoch"])
    a_cat = int(manifest["catalog_epoch"])
    t_bak = int(target_state["backup_epoch"])
    a_bak = int(manifest["backup_epoch"])
    t_ts = target_state.get("created_at")
    a_ts = str(manifest["created_at"])

    reason: str | None = None
    if t_cat > a_cat:
        reason = f"target_catalog_epoch:{t_cat}>{a_cat}"
    elif t_bak > a_bak:
        reason = f"target_backup_epoch:{t_bak}>{a_bak}"
    elif t_cat == a_cat and t_bak == a_bak and t_ts and parse_utc(str(t_ts)) > parse_utc(a_ts):
        reason = f"target_created_at:{t_ts}>{a_ts}"

    if reason is None:
        return {"downgrade": False, "overridden": False}
    if not allow_downgrade:
        raise DowngradeBlockedError(f"downgrade_blocked:{reason}")
    return {"downgrade": True, "overridden": True, "downgrade_detail": reason}


def _collect_families_from_bundle(bundle_path: Path, families: set[str]) -> None:
    bundle = load_json_dict(bundle_path)
    for origin in (bundle.get("origins") or {}).values():
        if isinstance(origin, Mapping) and str(origin.get("cohort") or "").lower() != "synthetic":
            fam = str(origin.get("family") or origin.get("family_id") or "").strip()
            if fam:
                families.add(fam)
    for row in bundle.get("validation") or ():
        if isinstance(row, Mapping) and str(row.get("cohort") or "").lower() != "synthetic":
            fam = str(row.get("family") or row.get("family_id") or "").strip()
            if fam:
                families.add(fam)


def extract_archive_train_families(staged_root: Path) -> set[str]:
    families: set[str] = set()
    for bp in (
        staged_root / "dev-bundle/bundle.json",
        *sorted(staged_root.glob("datasets/*/dev-bundle/bundle.json")),
    ):
        _collect_families_from_bundle(bp, families)
    for manifest_path in sorted(staged_root.glob("**/manifest.json")):
        if manifest_path.is_symlink():
            continue
        data = load_json_dict(manifest_path)
        for row in data.get("rows") or ():
            if isinstance(row, Mapping) and str(row.get("cohort") or "").lower() != "synthetic":
                fam = str(row.get("family_id") or row.get("family") or "").strip()
                if fam:
                    families.add(fam)
    for intake_path in (
        staged_root / "dev-cohort/intake-manifest.json",
        staged_root / "cohorts/development/intake-manifest.json",
    ):
        intake = load_json_dict(intake_path)
        for doc in intake.get("documents") or intake.get("entries") or ():
            if isinstance(doc, Mapping):
                fam = str(doc.get("family_id") or doc.get("family") or "").strip()
                if fam:
                    families.add(fam)
    return families


def persist_merged_unlearning(
    target_root: Path,
    manifest: Mapping[str, Any],
    merged_revoked: list[str],
    *,
    effective_catalog_epoch: int,
    effective_backup_epoch: int,
) -> None:
    atomic_write_json(
        target_root / BACKUP_STATE_FILE,
        {
            "schema": MANIFEST_SCHEMA_ID,
            "created_at": str(manifest["created_at"]),
            "backup_epoch": effective_backup_epoch,
            "catalog_epoch": effective_catalog_epoch,
            "profile": str(manifest["profile"]),
            "revoked_families": merged_revoked,
        },
    )
    for ws_state_path in (target_root / "ws-dev/state.json", target_root / "workspace/state.json"):
        if ws_state_path.is_file() and not ws_state_path.is_symlink():
            ws_state = load_json_dict(ws_state_path)
            ws_state["revoked_families"] = sorted(
                {f for f in (ws_state.get("revoked_families") or ()) if isinstance(f, str)} | set(merged_revoked)
            )
            ws_state["catalog_epoch"] = max(int(ws_state.get("catalog_epoch", 1)), effective_catalog_epoch)
            atomic_write_json(ws_state_path, ws_state)
    journal_paths = (
        target_root / "dev-bundle/journal.jsonl",
        *sorted(target_root.glob("datasets/*/dev-bundle/journal.jsonl")),
    )
    for journal_path in journal_paths:
        if journal_path.is_file() and not journal_path.is_symlink():
            journal = FileJournal(journal_path)
            existing = {
                str(ev.get("family")).strip()
                for ev in journal.verify()
                if ev.get("kind") == "grant.revoked" and isinstance(ev.get("family"), str)
            }
            for fam in merged_revoked:
                if fam not in existing:
                    journal.revoke(f"backup-restore:{fam}", actor="backup-restore", family=fam)


def swap_items_with_rollback(
    staged_root: Path,
    target_root: Path,
    item_paths: list[str],
    *,
    create_rollback: bool,
    swap_hook: Callable[[str], None] | None = None,
) -> Path | None:
    rollback_dir: Path | None = None
    if create_rollback:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        rollback_dir = target_root / PRE_RESTORE_DIR / stamp
        rollback_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    swapped: list[tuple[Path, Path | None]] = []
    try:
        for rel in item_paths:
            src = staged_root / rel
            dst = target_root / rel
            if not src.exists():
                continue
            saved: Path | None = None
            if dst.exists() or dst.is_symlink():
                if rollback_dir is not None:
                    saved = rollback_dir / rel
                    saved.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    shutil.move(str(dst), str(saved))
                elif dst.is_dir() and not dst.is_symlink():
                    shutil.rmtree(dst)
                else:
                    dst.unlink()
            dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.move(str(src), str(dst))
            swapped.append((dst, saved))
            if swap_hook is not None:
                swap_hook(rel)
    except BaseException:
        for dst, saved in reversed(swapped):
            if dst.exists() or dst.is_symlink():
                if dst.is_dir() and not dst.is_symlink():
                    shutil.rmtree(dst)
                else:
                    dst.unlink()
            if saved is not None and saved.exists():
                dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                shutil.move(str(saved), str(dst))
        raise
    return rollback_dir
