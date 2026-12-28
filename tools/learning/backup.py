"""Portable learning bundle backup, inspection, and anti-downgrade atomic restore.

Supports two profiles:
  - `weights-only`: `ws-dev/`, `models/`, root `state.json`/`SHA256SUMS`/`backup-state.json`,
    and optional `extensions/*/weights_dir` (discovered neutrally via `model.json`).
  - `full-learning`: everything in `weights-only` plus `dev-cohort/`, `dev-bundle/`, `synthetic/`.
"""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ops.scratch import Scratch

from .backup_archive import (
    MANIFEST_SCHEMA_ID,
    compute_item_digest,
    read_and_verify_archive,
    validate_member_path,
    write_deterministic_tar_gz,
)
from .backup_state import (
    BACKUP_STATE_FILE,
    PRE_RESTORE_DIR,
    RESTORE_AUDIT_FILE,
    DowngradeBlockedError,
    append_audit_jsonl,
    check_anti_downgrade,
    extract_archive_train_families,
    load_json_dict,
    persist_merged_unlearning,
    read_target_state,
    swap_items_with_rollback,
)
from .cohort_guard import DEFAULT_VALIDATION_SNAPSHOTS, guard_validation_disjoint
from .io_utils import sha256_file

from .layout import DEFAULT_LEARNING_DIR, STORAGE_LAYOUT_SCHEMA_ID, resolve_learning_root

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LEARNING_ROOT = DEFAULT_LEARNING_DIR
DEFAULT_EXTENSIONS_ROOT = ROOT / "extensions"

_VALID_PROFILES = frozenset({"weights-only", "full-learning"})
_WEIGHTS_ONLY_DIRS = ("workspace", "ws-dev", "models")
_WEIGHTS_ONLY_FILES = ("layout.json", "state.json", "SHA256SUMS", BACKUP_STATE_FILE)
_FULL_LEARNING_DIRS = ("cohorts", "datasets", "dev-cohort", "dev-bundle", "synthetic")
_DEFAULT_SKIP_CACHE_DIRS = (
    "__pycache__",
    ".cache",
    "local-cache",
    "neon-cache",
    "neon-contact-cache",
    ".ruff_cache",
    "backups",
)

__all__ = [
    "BACKUP_STATE_FILE",
    "DEFAULT_EXTENSIONS_ROOT",
    "DEFAULT_LEARNING_ROOT",
    "PRE_RESTORE_DIR",
    "RESTORE_AUDIT_FILE",
    "BackupPolicy",
    "DowngradeBlockedError",
    "RestorePolicy",
    "create_learning_backup",
    "default_backup_out_path",
    "inspect_learning_backup",
    "restore_learning_backup",
]


@dataclass(frozen=True)
class BackupPolicy:
    """Typed policy controlling learning backup creation."""

    profile: str = "weights-only"
    include_extension_weights: bool = False
    include_cache: bool = False
    model_family: str | None = None
    max_files: int = 50_000
    max_uncompressed_bytes: int = 4 * 1024 * 1024 * 1024
    allow_symlinks: bool = False
    skip_cache_dirs: tuple[str, ...] = _DEFAULT_SKIP_CACHE_DIRS

    def __post_init__(self) -> None:
        if self.profile not in _VALID_PROFILES:
            raise ValueError(f"invalid_backup_profile:{self.profile}")
        if self.max_files <= 0 or self.max_uncompressed_bytes <= 0:
            raise ValueError("invalid_backup_limits")
        if self.model_family is not None:
            cleaned = str(self.model_family).strip()
            if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
                raise ValueError(f"invalid_backup_model_family:{self.model_family!r}")


def default_backup_out_path(
    learning_root: Path | str | None = None,
    *,
    profile: str = "weights-only",
    model_family: str | None = None,
    created_at: datetime | None = None,
) -> Path:
    """Compute canonical backup path inside `learning/backups/` or `learning/models/<family>/backups/`."""
    base = resolve_learning_root(learning_root)
    stamp = (created_at or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    if model_family:
        fam = validate_member_path(str(model_family).strip())
        return base / "models" / fam / "backups" / f"{profile}-{stamp}.tar.gz"
    return base / "backups" / f"{profile}-{stamp}.tar.gz"


@dataclass(frozen=True)
class RestorePolicy:
    """Fail-closed policy controlling anti-downgrade, unlearning, and rollback during restore."""

    dry_run: bool = True
    allow_downgrade: bool = False
    downgrade_reason: str = ""
    create_rollback: bool = True
    verify_cohort_isolation: bool = True
    max_files: int = 50_000
    max_uncompressed_bytes: int = 4 * 1024 * 1024 * 1024
    allow_symlinks: bool = False

    def __post_init__(self) -> None:
        if self.allow_downgrade and not str(self.downgrade_reason).strip():
            raise ValueError("downgrade_reason_required")
        if self.max_files <= 0 or self.max_uncompressed_bytes <= 0:
            raise ValueError("invalid_restore_limits")


def _git_rev(repo_root: Path = ROOT) -> str:
    git_bin = shutil.which("git")
    if not git_bin:
        return "unknown"
    try:
        proc = subprocess.run(  # noqa: S603
            [git_bin, "rev-parse", "--short=12", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        out = proc.stdout.strip()
        return out if proc.returncode == 0 and out else "unknown"
    except OSError:
        return "unknown"


def _host_fingerprint() -> str:
    raw = f"{platform.node()}:{platform.system()}:{platform.machine()}".encode()
    return hashlib.sha256(raw).hexdigest()


def _collect_dir_files(
    base_dir: Path,
    arc_prefix: str,
    *,
    skip_dirs: frozenset[str],
    allow_symlinks: bool,
) -> list[tuple[str, Path]]:
    collected: list[tuple[str, Path]] = []
    if not base_dir.is_dir():
        return collected
    if base_dir.is_symlink() and not allow_symlinks:
        raise ValueError(f"source_symlink_forbidden:{base_dir.name}")
    for root_str, dirnames, filenames in os.walk(base_dir, followlinks=False):
        root_path = Path(root_str)
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
        for d in list(dirnames):
            if (root_path / d).is_symlink() and not allow_symlinks:
                raise ValueError(f"source_symlink_forbidden:{d}")
        for fname in sorted(filenames):
            fpath = root_path / fname
            if fpath.is_symlink():
                if not allow_symlinks:
                    raise ValueError(f"source_symlink_forbidden:{fname}")
                continue
            if not fpath.is_file():
                continue
            rel = f"{arc_prefix}/{fpath.relative_to(base_dir).as_posix()}"
            collected.append((validate_member_path(rel), fpath))
    return collected


def _discover_extension_weights(extensions_root: Path) -> list[tuple[str, Path]]:
    """Neutrally discover `weights_dir` from `<extensions_root>/*/model.json`."""
    found: list[tuple[str, Path]] = []
    if not extensions_root.is_dir():
        return found
    for ext_dir in sorted(p for p in extensions_root.iterdir() if p.is_dir() and not p.is_symlink()):
        model_meta = load_json_dict(ext_dir / "model.json")
        wdir_raw = model_meta.get("weights_dir")
        if not isinstance(wdir_raw, str) or not wdir_raw.strip():
            continue
        wdir = Path(wdir_raw)
        if not wdir.is_absolute():
            cand = ext_dir / wdir
            wdir = cand if cand.is_dir() else (extensions_root.parent / wdir)
        if wdir.is_dir() and not wdir.is_symlink():
            found.append((ext_dir.name, wdir))
    return found


def _collect_cohorts(learning_root: Path, profile: str) -> list[str]:
    cohorts: set[str] = set()
    if profile == "full-learning":
        if (learning_root / "synthetic").is_dir() or (learning_root / "cache/synthetic").is_dir():
            cohorts.add("synthetic")
        has_dev = any(
            (learning_root / rel).is_dir()
            for rel in ("dev-cohort", "dev-bundle", "cohorts/development", "datasets")
        )
        if has_dev:
            cohorts.add("development")
    bundle_paths = [
        learning_root / "dev-bundle/bundle.json",
        *sorted(learning_root.glob("datasets/*/dev-bundle/bundle.json")),
    ]
    for bp in bundle_paths:
        for origin in (load_json_dict(bp).get("origins") or {}).values():
            if isinstance(origin, Mapping) and origin.get("cohort"):
                cohorts.add(str(origin["cohort"]).strip().lower())
    return sorted(cohorts) if cohorts else ["development"]


def _build_sources_list(
    learning_root: Path,
    extensions_root: Path,
    policy: BackupPolicy,
) -> list[tuple[str, str, Path, bool]]:
    sources: list[tuple[str, str, Path, bool]] = []
    if policy.model_family is not None:
        fam = validate_member_path(str(policy.model_family).strip())
        model_dir = learning_root / "models" / fam
        if model_dir.is_dir():
            sources.append((f"model:{fam}", f"models/{fam}", model_dir, True))
        for fname in ("layout.json", "state.json", BACKUP_STATE_FILE):
            p = learning_root / fname
            if p.is_file() and not p.is_symlink():
                sources.append(("metadata", fname, p, False))
        if policy.profile == "full-learning":
            ds_dir = learning_root / "datasets" / fam
            if ds_dir.is_dir():
                sources.append((f"dataset:{fam}", f"datasets/{fam}", ds_dir, True))
        return sources
    for dname in _WEIGHTS_ONLY_DIRS:
        p = learning_root / dname
        if p.is_dir():
            sources.append((dname, dname, p, True))
    for fname in _WEIGHTS_ONLY_FILES:
        p = learning_root / fname
        if p.is_file() and not p.is_symlink():
            sources.append(("metadata", fname, p, False))
    if policy.profile == "full-learning":
        for dname in _FULL_LEARNING_DIRS:
            p = learning_root / dname
            if p.is_dir():
                sources.append((dname, dname, p, True))
        if policy.include_cache and (learning_root / "cache").is_dir():
            sources.append(("cache", "cache", learning_root / "cache", True))
    if policy.include_extension_weights:
        for ext_name, wdir in _discover_extension_weights(extensions_root):
            sources.append((f"extension:{ext_name}", f"extension-weights/{ext_name}", wdir, True))
    return sources


def create_learning_backup(
    out_path: Path | str,
    *,
    profile: str = "weights-only",
    learning_root: Path | str = DEFAULT_LEARNING_ROOT,
    extensions_root: Path | str = DEFAULT_EXTENSIONS_ROOT,
    policy: BackupPolicy | None = None,
    backup_epoch: int | None = None,
    catalog_epoch: int | None = None,
    revoked_families: Iterable[str] = (),
    created_at: datetime | None = None,
) -> dict[str, Any]:
    """Create a deterministic, SHA-256-verified learning backup archive (`tar.gz`)."""
    eff_policy = policy if policy is not None else BackupPolicy(profile=profile)
    l_root = Path(learning_root)
    ext_root = Path(extensions_root)
    skip_dirs = frozenset(eff_policy.skip_cache_dirs)
    target_state = read_target_state(l_root)
    ts = (created_at or datetime.now(UTC)).astimezone(UTC)

    eff_backup_epoch = int(backup_epoch) if backup_epoch is not None else max(1, target_state["backup_epoch"] + 1)
    eff_catalog_epoch = int(catalog_epoch) if catalog_epoch is not None else max(1, target_state["catalog_epoch"])
    merged_revoked = sorted(
        set(target_state["revoked_families"]) | {str(f).strip() for f in revoked_families if str(f).strip()}
    )

    items: list[dict[str, Any]] = []
    file_entries: list[dict[str, Any]] = []
    staged_files: list[tuple[str, Path]] = []
    total_bytes = 0

    for role, arc_path, src_path, is_dir in _build_sources_list(l_root, ext_root, eff_policy):
        pairs = (
            _collect_dir_files(src_path, arc_path, skip_dirs=skip_dirs, allow_symlinks=eff_policy.allow_symlinks)
            if is_dir
            else [(validate_member_path(arc_path), src_path)]
        )
        item_entries: list[dict[str, Any]] = []
        for rel, fpath in pairs:
            if len(staged_files) + 1 > eff_policy.max_files:
                raise ValueError("backup_max_files_exceeded")
            size = fpath.stat().st_size
            total_bytes += size
            if total_bytes > eff_policy.max_uncompressed_bytes:
                raise ValueError("backup_max_bytes_exceeded")
            digest = sha256_file(fpath)
            entry = {"path": rel, "bytes": size, "sha256": digest}
            item_entries.append(entry)
            file_entries.append(entry)
            staged_files.append((rel, fpath))
        items.append(
            {
                "role": role,
                "path": validate_member_path(arc_path),
                "bytes": sum(e["bytes"] for e in item_entries),
                "file_count": len(item_entries),
                "sha256": compute_item_digest(item_entries),
            }
        )

    manifest = {
        "schema": MANIFEST_SCHEMA_ID,
        "created_at": ts.isoformat(),
        "backup_epoch": eff_backup_epoch,
        "catalog_epoch": eff_catalog_epoch,
        "profile": eff_policy.profile,
        "unidock_git_rev": _git_rev(),
        "source_host_fingerprint": _host_fingerprint(),
        "cohorts": _collect_cohorts(l_root, eff_policy.profile),
        "revoked_families": merged_revoked,
        "include_extension_weights": eff_policy.include_extension_weights,
        "archive_format": "tar.gz",
        "scope": "model-family" if eff_policy.model_family else "all",
        "model_family": eff_policy.model_family,
        "storage_layout_schema": STORAGE_LAYOUT_SCHEMA_ID,
        "items": items,
        "files": sorted(file_entries, key=lambda e: e["path"]),
    }

    dest = Path(out_path)
    write_deterministic_tar_gz(dest, manifest, staged_files)
    verified = inspect_learning_backup(
        dest,
        max_files=eff_policy.max_files,
        max_uncompressed_bytes=eff_policy.max_uncompressed_bytes,
    )
    return {
        "ok": True,
        "archive": str(dest),
        "archive_sha256": sha256_file(dest),
        "archive_bytes": dest.stat().st_size,
        "manifest": verified["manifest"],
    }


def inspect_learning_backup(
    archive_path: Path | str,
    *,
    max_files: int = 50_000,
    max_uncompressed_bytes: int = 4 * 1024 * 1024 * 1024,
) -> dict[str, Any]:
    """Validate backup schema, archive safety, and all SHA-256 digests without modifying target dirs."""
    manifest, actual_files = read_and_verify_archive(
        Path(archive_path),
        extract_dir=None,
        max_files=max_files,
        max_uncompressed_bytes=max_uncompressed_bytes,
    )
    return {
        "ok": True,
        "schema": manifest["schema"],
        "profile": manifest["profile"],
        "created_at": manifest["created_at"],
        "backup_epoch": manifest["backup_epoch"],
        "catalog_epoch": manifest["catalog_epoch"],
        "cohorts": manifest["cohorts"],
        "revoked_families": manifest["revoked_families"],
        "file_count": len(actual_files),
        "total_bytes": sum(sz for sz, _ in actual_files.values()),
        "manifest": manifest,
    }


def restore_learning_backup(
    archive_path: Path | str,
    *,
    target_root: Path | str = DEFAULT_LEARNING_ROOT,
    validation_snapshots_dir: Path | None = DEFAULT_VALIDATION_SNAPSHOTS,
    policy: RestorePolicy | None = None,
    _swap_hook: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Verify, anti-downgrade guard, cohort-check, and atomically restore a learning backup."""
    eff_policy = policy if policy is not None else RestorePolicy()
    t_root = Path(target_root)
    if not eff_policy.allow_symlinks and t_root.exists() and t_root.is_symlink():
        raise ValueError("restore_target_symlink_forbidden")

    with Scratch() as tmp:
        staged_root = Path(tmp) / "staged"
        manifest, actual_files = read_and_verify_archive(
            Path(archive_path),
            extract_dir=staged_root,
            max_files=eff_policy.max_files,
            max_uncompressed_bytes=eff_policy.max_uncompressed_bytes,
        )
        target_state = read_target_state(t_root)
        downgrade_info = check_anti_downgrade(target_state, manifest, allow_downgrade=eff_policy.allow_downgrade)

        cohort_report: dict[str, Any] = {"skipped": True}
        if eff_policy.verify_cohort_isolation:
            train_families = extract_archive_train_families(staged_root)
            cohort_report = guard_validation_disjoint(train_families, validation_snapshots_dir)

        merged_revoked = sorted(set(target_state["revoked_families"]) | set(manifest["revoked_families"]))
        eff_catalog_epoch = max(int(target_state["catalog_epoch"]), int(manifest["catalog_epoch"]))
        eff_backup_epoch = max(int(target_state["backup_epoch"]), int(manifest["backup_epoch"]))
        item_paths = [validate_member_path(str(it["path"])) for it in manifest["items"]]

        report: dict[str, Any] = {
            "ok": True,
            "dry_run": eff_policy.dry_run,
            "profile": manifest["profile"],
            "catalog_epoch": eff_catalog_epoch,
            "backup_epoch": eff_backup_epoch,
            "downgrade": downgrade_info["downgrade"],
            "downgrade_overridden": downgrade_info["overridden"],
            "revoked_families": merged_revoked,
            "cohort_guard": cohort_report,
            "file_count": len(actual_files),
            "items": item_paths,
            "rollback_dir": None,
        }
        if eff_policy.dry_run:
            return report

        t_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        rollback_dir = swap_items_with_rollback(
            staged_root,
            t_root,
            item_paths,
            create_rollback=eff_policy.create_rollback,
            swap_hook=_swap_hook,
        )
        persist_merged_unlearning(
            t_root,
            manifest,
            merged_revoked,
            effective_catalog_epoch=eff_catalog_epoch,
            effective_backup_epoch=eff_backup_epoch,
        )
        report["rollback_dir"] = str(rollback_dir) if rollback_dir is not None else None
        append_audit_jsonl(
            t_root / RESTORE_AUDIT_FILE,
            {
                "ts": datetime.now(UTC).isoformat(),
                "action": "learning_backup_restore",
                "archive": Path(archive_path).name,
                "profile": manifest["profile"],
                "archive_catalog_epoch": manifest["catalog_epoch"],
                "archive_backup_epoch": manifest["backup_epoch"],
                "downgrade_overridden": downgrade_info["overridden"],
                "reason": eff_policy.downgrade_reason if downgrade_info["overridden"] else "normal_restore",
                "revoked_families_count": len(merged_revoked),
            },
        )
        return report
