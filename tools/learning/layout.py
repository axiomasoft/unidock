"""Dedicated `learning/` workspace layout, schema validation, and per-family path helpers.

Keeps long-lived learning assets (cohorts, trained weights, per-family datasets,
and portable backups) strictly separated from Rust build outputs in `target/`.
The rebuildable Python ML/TSR virtualenv remains under `target/learning/env/`
(overridable via `UNIDOCK_LEARNING_ENV`).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import jsonschema

from .io_utils import atomic_write_json
from .trainers.registry import default_trainer_registry

ROOT = Path(__file__).resolve().parents[2]
ENV_LEARNING_ROOT = "UNIDOCK_LEARNING_ROOT"
ENV_LEARNING_VENV = "UNIDOCK_LEARNING_ENV"
DEFAULT_LEARNING_DIR = ROOT / "learning"
DEFAULT_LEARNING_ENV_DIR = ROOT / "target/learning/env"

STORAGE_LAYOUT_SCHEMA_ID = "learning-storage-layout/1"
DATASET_ENVELOPE_SCHEMA_ID = "learning-dataset-envelope/1"
STORAGE_LAYOUT_SCHEMA_PATH = ROOT / "schemas/learning/v1/storage-layout.json"
DATASET_ENVELOPE_SCHEMA_PATH = ROOT / "schemas/learning/v1/dataset-envelope.json"

_FAMILY_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")

__all__ = [
    "DATASET_ENVELOPE_SCHEMA_ID",
    "DEFAULT_LEARNING_DIR",
    "DEFAULT_LEARNING_ENV_DIR",
    "ENV_LEARNING_ROOT",
    "ENV_LEARNING_VENV",
    "STORAGE_LAYOUT_SCHEMA_ID",
    "LearningPaths",
    "build_layout_manifest",
    "check_learning_layout",
    "init_learning_layout",
    "resolve_env_dir",
    "resolve_learning_root",
    "validate_dataset_envelope",
    "validate_storage_layout_dict",
]


def _validate_family_name(family_id: str) -> str:
    cleaned = str(family_id).strip()
    if not _FAMILY_ID_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"invalid_model_family:{family_id!r}")
    return cleaned


def resolve_learning_root(root: Path | str | None = None) -> Path:
    """Resolve `learning/` root directory from explicit argument, env var, or repo default."""
    if root is not None:
        return Path(root)
    env_val = os.environ.get(ENV_LEARNING_ROOT, "").strip()
    return Path(env_val) if env_val else DEFAULT_LEARNING_DIR


def resolve_env_dir(env_dir: Path | str | None = None) -> Path:
    """Resolve rebuildable Python ML/TSR venv path (`target/learning/env` by default)."""
    if env_dir is not None:
        return Path(env_dir)
    env_val = os.environ.get(ENV_LEARNING_VENV, "").strip()
    return Path(env_val) if env_val else DEFAULT_LEARNING_ENV_DIR


@lru_cache(maxsize=16)
def _load_validator(schema_path: Path) -> jsonschema.Draft202012Validator:
    if schema_path.is_symlink() or not schema_path.is_file():
        raise FileNotFoundError(f"missing_learning_schema:{schema_path}")
    raw = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(raw)
    return jsonschema.Draft202012Validator(raw)


def validate_storage_layout_dict(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a layout manifest dict against `schemas/learning/v1/storage-layout.json`."""
    obj = dict(raw)
    errors = list(_load_validator(STORAGE_LAYOUT_SCHEMA_PATH).iter_errors(obj))
    if errors:
        raise ValueError(f"storage_layout_invalid:{errors[0].message}")
    return obj


def _resolve_family_schema_path(family_id: str | None, schema_ref: str) -> Path:
    if schema_ref:
        candidate = ROOT / schema_ref
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    if family_id:
        plugin = default_trainer_registry().get(family_id)
        if plugin is not None and plugin.spec.dataset_storage_schema:
            return ROOT / plugin.spec.dataset_storage_schema
    raise ValueError(f"unknown_family_dataset_schema:{family_id or schema_ref}")


def validate_dataset_envelope(
    raw: Mapping[str, Any],
    *,
    family_id: str | None = None,
) -> dict[str, Any]:
    """Validate common D15 dataset envelope AND its per-model-family storage payload."""
    obj = dict(raw)
    env_errors = list(_load_validator(DATASET_ENVELOPE_SCHEMA_PATH).iter_errors(obj))
    if env_errors:
        raise ValueError(f"dataset_envelope_invalid:{env_errors[0].message}")
    resolved_family = str(obj["model_family"])
    if family_id is not None and resolved_family != family_id:
        raise ValueError(f"dataset_family_mismatch:{resolved_family}!={family_id}")
    schema_path = _resolve_family_schema_path(resolved_family, str(obj["family_storage_schema"]))
    payload_errors = list(_load_validator(schema_path).iter_errors(obj["payload"]))
    if payload_errors:
        raise ValueError(f"dataset_payload_invalid:{resolved_family}:{payload_errors[0].message}")
    return obj


@dataclass(frozen=True)
class LearningPaths:
    """Typed path resolver for the dedicated `learning/` workspace layout."""

    root: Path

    @classmethod
    def from_root(cls, root: Path | str | None = None) -> LearningPaths:
        return cls(root=resolve_learning_root(root))

    @property
    def layout_file(self) -> Path:
        return self.root / "layout.json"

    @property
    def cohorts_dir(self) -> Path:
        return self.root / "cohorts"

    @property
    def dev_cohort_dir(self) -> Path:
        return self.cohorts_dir / "development"

    @property
    def sourcing_dir(self) -> Path:
        return self.cohorts_dir / "sourcing"

    @property
    def models_dir(self) -> Path:
        return self.root / "models"

    @property
    def datasets_dir(self) -> Path:
        return self.root / "datasets"

    @property
    def workspace_dir(self) -> Path:
        return self.root / "workspace"

    @property
    def backups_dir(self) -> Path:
        return self.root / "backups"

    @property
    def cache_dir(self) -> Path:
        return self.root / "cache"

    @property
    def synthetic_dir(self) -> Path:
        return self.cache_dir / "synthetic"

    @property
    def bundles_cache_dir(self) -> Path:
        return self.cache_dir / "bundles"

    @property
    def dev_bundle_dir(self) -> Path:
        return self.dataset_dir("critic_v2") / "dev-bundle"

    def model_dir(self, family_id: str) -> Path:
        return self.models_dir / _validate_family_name(family_id)

    def model_backups_dir(self, family_id: str) -> Path:
        return self.model_dir(family_id) / "backups"

    def dataset_dir(self, family_id: str) -> Path:
        return self.datasets_dir / _validate_family_name(family_id)


def _compression_for_format(storage_format: str) -> str:
    if storage_format in ("tar.gz", "jsonl.gz"):
        return "gzip"
    if storage_format == "parquet":
        return "zstd"
    return "none"


def build_layout_manifest(paths: LearningPaths) -> dict[str, Any]:
    """Build a schema-validated `learning-storage-layout/1` manifest from `TrainerRegistry`."""
    del paths
    families: dict[str, dict[str, Any]] = {}
    for plugin in default_trainer_registry().all():
        spec = plugin.spec
        fmt = spec.dataset_storage_format or "directory"
        families[spec.family_id] = {
            "dataset_schema": spec.dataset_storage_schema,
            "model_dir": f"models/{spec.family_id}",
            "dataset_dir": f"datasets/{spec.family_id}",
            "backups_dir": f"models/{spec.family_id}/backups",
            "storage_format": fmt,
            "compression": _compression_for_format(fmt),
            "requires_image_crops": bool(spec.requires_image_crops),
            "contour": spec.contour,
        }
    manifest: dict[str, Any] = {
        "schema": STORAGE_LAYOUT_SCHEMA_ID,
        "root_name": "learning",
        "env_dir_default": "target/learning/env",
        "directories": {
            "cohorts": "cohorts",
            "models": "models",
            "datasets": "datasets",
            "workspace": "workspace",
            "backups": "backups",
            "cache": "cache",
        },
        "compression_policy": {
            "snapshots": "gzip",
            "backups": "tar.gz",
            "deduplicate_crops": True,
            "regenerable_cache_dirs": ["cache/synthetic", "cache/bundles"],
        },
        "backup_layout": {
            "global_backups_dir": "backups",
            "per_family_backups_template": "models/{model_family}/backups",
            "default_scope": "all",
        },
        "model_families": families,
    }
    return validate_storage_layout_dict(manifest)


def init_learning_layout(root: Path | str | None = None) -> dict[str, Any]:
    """Create standard `learning/` directories and atomically write validated `layout.json`."""
    paths = LearningPaths.from_root(root)
    if paths.root.exists() and paths.root.is_symlink():
        raise ValueError("learning_root_symlink_forbidden")
    dirs_to_create = [
        paths.root,
        paths.cohorts_dir,
        paths.dev_cohort_dir,
        paths.models_dir,
        paths.datasets_dir,
        paths.workspace_dir,
        paths.backups_dir,
        paths.cache_dir,
        paths.synthetic_dir,
        paths.bundles_cache_dir,
    ]
    for plugin in default_trainer_registry().all():
        fid = plugin.spec.family_id
        dirs_to_create.extend(
            [
                paths.model_dir(fid),
                paths.model_backups_dir(fid),
                paths.dataset_dir(fid),
            ]
        )
    for d in dirs_to_create:
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
    manifest = build_layout_manifest(paths)
    atomic_write_json(paths.layout_file, manifest)
    return {
        "ok": True,
        "root": str(paths.root),
        "layout_file": str(paths.layout_file),
        "model_families": sorted(manifest["model_families"].keys()),
        "manifest": manifest,
    }


def check_learning_layout(root: Path | str | None = None) -> dict[str, Any]:
    """Verify `learning/layout.json`, all per-family dataset schemas, and directory presence."""
    paths = LearningPaths.from_root(root)
    errors: list[str] = []
    manifest: dict[str, Any] = {}
    if not paths.layout_file.is_file() or paths.layout_file.is_symlink():
        errors.append(f"missing_layout_manifest:{paths.layout_file}")
    else:
        try:
            raw = json.loads(paths.layout_file.read_text(encoding="utf-8"))
            manifest = validate_storage_layout_dict(raw)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            errors.append(f"invalid_layout_manifest:{exc}")

    family_status: dict[str, dict[str, Any]] = {}
    for plugin in default_trainer_registry().all():
        spec = plugin.spec
        schema_path = ROOT / spec.dataset_storage_schema if spec.dataset_storage_schema else None
        schema_ok = False
        if schema_path is not None and schema_path.is_file() and not schema_path.is_symlink():
            try:
                _load_validator(schema_path)
                schema_ok = True
            except (OSError, json.JSONDecodeError, jsonschema.SchemaError):
                schema_ok = False
        if not schema_ok:
            errors.append(f"invalid_family_schema:{spec.family_id}")
        family_status[spec.family_id] = {
            "schema_path": spec.dataset_storage_schema,
            "schema_ok": schema_ok,
            "storage_format": spec.dataset_storage_format,
            "requires_image_crops": spec.requires_image_crops,
            "model_dir_exists": paths.model_dir(spec.family_id).is_dir(),
            "dataset_dir_exists": paths.dataset_dir(spec.family_id).is_dir(),
            "backups_dir_exists": paths.model_backups_dir(spec.family_id).is_dir(),
        }

    return {
        "ok": not errors,
        "schema": STORAGE_LAYOUT_SCHEMA_ID,
        "root": str(paths.root),
        "layout_file_exists": paths.layout_file.is_file(),
        "global_backups_dir_exists": paths.backups_dir.is_dir(),
        "cohorts_dir_exists": paths.cohorts_dir.is_dir(),
        "cache_dir_exists": paths.cache_dir.is_dir(),
        "families": family_status,
        "errors": errors,
    }
