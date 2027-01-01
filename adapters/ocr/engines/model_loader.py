"""Read-only fail-closed runtime ModelBundleLoader bridging learning Registry state into OCR."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adapters.ocr.engines.critic_v2 import MultiTaskCellCriticV2Model

DEFAULT_ALLOWED_ADMISSIONS: frozenset[str] = frozenset({"reviewed-shadow", "human-gold-reviewed"})
SYNTHETIC_SHADOW_ADMISSION = "synthetic-shadow"
MODEL_SILVER_SHADOW_ADMISSION = "model-silver-shadow"
_SAFE_COMPONENT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

JSON_ARTIFACT_FIELDS: Mapping[str, str] = {
    "tsr_edge_model.json": "tsr_edge_model",
    "meta_scorer.json": "meta_scorer",
    "post_calibrator.json": "post_calibrator",
    "certificates.json": "certificates",
    "cascade_calibration.json": "cascade_calibration",
}

KNOWN_MODEL_ARTIFACTS: frozenset[str] = frozenset(
    {"critic_v2.weights.bin", "critic_v2.manifest.json", *JSON_ARTIFACT_FIELDS.keys()}
)


class ModelLoadError(ValueError):
    """Raised when a runtime model bundle fails integrity, revocation, admission, or epoch checks."""


@dataclass(frozen=True)
class ModelLoadPolicy:
    """Fail-closed policy governing runtime loading of promoted learning artifacts."""

    allowed_admissions: frozenset[str] = DEFAULT_ALLOWED_ADMISSIONS
    allow_synthetic_shadow: bool = False
    allow_model_silver_shadow: bool = False
    min_catalog_epoch: int = 1
    required_artifacts: frozenset[str] = frozenset()
    require_non_empty_catalog: bool = False
    resolve_rollout_active: bool = True

    def effective_admissions(self) -> frozenset[str]:
        extra: set[str] = set()
        if self.allow_synthetic_shadow:
            extra.add(SYNTHETIC_SHADOW_ADMISSION)
        if self.allow_model_silver_shadow:
            extra.add(MODEL_SILVER_SHADOW_ADMISSION)
        return self.allowed_admissions | frozenset(extra) if extra else self.allowed_admissions


@dataclass(frozen=True)
class VerifiedModelBundle:
    """Verified, immutable runtime payloads loaded from a learning Registry workspace."""

    registry_root: Path
    catalog_epoch: int
    loaded_versions: dict[str, dict[str, Any]] = field(default_factory=dict)
    artifact_shas: dict[str, str] = field(default_factory=dict)
    critic_v2: MultiTaskCellCriticV2Model | None = None
    critic_v2_manifest: dict[str, Any] | None = None
    tsr_edge_model: dict[str, Any] | None = None
    meta_scorer: dict[str, Any] | None = None
    post_calibrator: dict[str, Any] | None = None
    certificates: dict[str, Any] | None = None
    cascade_calibration: dict[str, Any] | None = None


def _validate_component(name: str, *, label: str) -> str:
    if not isinstance(name, str) or not _SAFE_COMPONENT_RE.fullmatch(name) or name in (".", ".."):
        raise ModelLoadError(f"unsafe_{label}:{name!r}")
    return name


def _validate_sha_hex(digest: Any, *, label: str) -> str:
    if not isinstance(digest, str) or not _SHA256_HEX_RE.fullmatch(digest.lower()):
        raise ModelLoadError(f"invalid_sha256:{label}")
    return digest.lower()


def _safe_join(root: Path, root_resolved: Path, *parts: str, label: str) -> Path:
    cur = root
    for part in parts:
        clean = _validate_component(part, label=label)
        cur = cur / clean
        if cur.is_symlink():
            raise ModelLoadError(f"symlink_forbidden:{label}:{clean}")
    resolved = cur.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ModelLoadError(f"path_escape:{label}:{cur}")
    return cur


def _read_verified_file(path: Path, expected_sha: str, root_resolved: Path, *, label: str) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ModelLoadError(f"missing_artifact:{label}")
    if not path.resolve().is_relative_to(root_resolved):
        raise ModelLoadError(f"path_escape:{label}")
    raw = path.read_bytes()
    actual = hashlib.sha256(raw).hexdigest()
    if actual != expected_sha:
        raise ModelLoadError(f"sha256_mismatch:{label}:{actual}!={expected_sha}")
    return raw


def _collect_revoked_tokens(state: Mapping[str, Any]) -> tuple[set[str], set[tuple[str, str, str]]]:
    tokens: set[str] = set()
    triples: set[tuple[str, str, str]] = set()
    for field_name in ("disabled", "disabled_versions", "revoked", "revoked_versions"):
        raw = state.get(field_name)
        if not isinstance(raw, (list, tuple, set)):
            continue
        for item in raw:
            if isinstance(item, str):
                tokens.add(item)
                head, sep, version = item.rpartition("/")
                if _SHA256_HEX_RE.fullmatch(version.lower()):
                    tokens.add(head + sep + version.lower())
            elif isinstance(item, Mapping):
                eng = str(item.get("engine") or "")
                tsk = str(item.get("task") or "")
                ver = str(item.get("version") or "")
                if eng and tsk and ver:
                    triples.add((eng, tsk, ver.lower()))
    return tokens, triples


def _is_entry_revoked(
    state: Mapping[str, Any],
    catalog_key: str,
    entry: Mapping[str, Any],
    manifest: Mapping[str, Any] | None = None,
) -> bool:
    tokens, triples = _collect_revoked_tokens(state)
    eng = str(entry.get("engine") or "")
    tsk = str(entry.get("task") or "")
    ver = str(entry.get("version") or "").lower()
    if catalog_key in tokens or ver in tokens or f"{eng}/{tsk}/{ver}" in tokens:
        return True
    if (eng, tsk, ver) in triples:
        return True
    for obj in (entry, manifest):
        if obj is None:
            continue
        if obj.get("disabled") is True or obj.get("revoked") is True:
            return True
        if str(obj.get("status") or "").lower() in ("disabled", "revoked"):
            return True
    return False


def _active_version(cfg: Any, managed: bool) -> str | None:
    if not isinstance(cfg, Mapping) or not cfg.get("active_sha"):
        return None
    active = _validate_sha_hex(cfg["active_sha"], label="active_sha")
    # Legacy static registries may supply just the explicit version.
    if not managed and set(cfg) == {"active_sha"}:
        return active
    stage = cfg.get("stage")
    if stage not in ("shadow", "canary_5", "canary_20", "promoted", "rolled_back"):
        return None
    if not cfg.get("candidate_sha"):
        return None
    candidate = _validate_sha_hex(cfg["candidate_sha"], label="candidate_sha")
    stable = cfg.get("stable_sha")
    if stable is not None:
        stable = _validate_sha_hex(stable, label="stable_sha")
    if candidate == stable:
        return None
    expected = candidate if stage == "promoted" else stable
    return active if active == expected else None


def _select_catalog_keys(
    state: Mapping[str, Any],
    explicit_keys: Sequence[str] | None,
    *,
    resolve_rollout_active: bool,
) -> tuple[str, ...]:
    """Resolve each learning family once. Only explicit diagnostics may select an inactive candidate."""
    catalog: Mapping[str, Any] = state["catalog"]
    if explicit_keys is not None:
        return tuple(explicit_keys)
    if not resolve_rollout_active:
        return tuple(sorted(catalog))
    rollouts = state.get("rollouts", {})
    if not isinstance(rollouts, Mapping):
        raise ModelLoadError("invalid_rollouts")
    families: dict[str, set[str]] = {}
    for family, cfg in rollouts.items():
        if not isinstance(cfg, Mapping):
            return ()  # Corrupt state cannot authorize any automatic selection.
        for attribute in ("candidate_sha", "stable_sha", "active_sha"):
            if cfg.get(attribute):
                version = _validate_sha_hex(cfg[attribute], label=attribute)
                families.setdefault(version, set()).add(family)
    groups: dict[tuple[str, str], list[str]] = {}
    for key, entry in sorted(catalog.items()):
        if not isinstance(entry, Mapping):
            raise ModelLoadError(f"unknown_catalog_key:{key}")
        group = (str(entry.get("engine") or ""), str(entry.get("task") or ""))
        groups.setdefault(group, []).append(key)

    selected: list[str] = []
    matched: set[str] = set()
    for (_, task), entries in sorted(groups.items()):
        managed = {
            k.rsplit("-", 1)[0] for k in entries if k.endswith(("-tuned", "-shadow", "-stable", "-cand", "-base"))
        }
        names = managed or {n for n in rollouts if n == task or any(k == n or k.startswith(f"{n}-") for k in entries)}
        # Version identity also covers legacy aliases unrelated to the task name.
        for key in entries:
            names.update(families.get(str(catalog[key].get("version")).lower(), set()))
        if not names:
            selected.extend(entries)
            continue
        if len(names) != 1 or names & matched:
            raise ModelLoadError("ambiguous_rollout")
        matched.update(names)
        name = next(iter(names))
        active = _active_version(rollouts.get(name), bool(managed))
        if active is None:
            continue
        hits = [k for k in entries if str(catalog[k].get("version")).lower() == active]
        if not hits:
            raise ModelLoadError(f"rollout_active_missing:{name}:{active}")
        selected.append(hits[0])
    for name in set(rollouts) - matched:
        if _active_version(rollouts[name], False) is not None:
            raise ModelLoadError(f"rollout_active_missing:{name}")
    return tuple(selected)


def _decode_json_dict(raw: bytes, *, label: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ModelLoadError(f"invalid_json:{label}:{exc}") from exc
    if not isinstance(parsed, dict):
        raise ModelLoadError(f"expected_json_object:{label}")
    return parsed


def _load_critic_pair(
    raw_files: Mapping[str, bytes],
    file_shas: Mapping[str, str],
) -> tuple[MultiTaskCellCriticV2Model, dict[str, Any]]:
    if "critic_v2.manifest.json" not in raw_files:
        raise ModelLoadError("missing_critic_v2_manifest")
    manifest = _decode_json_dict(raw_files["critic_v2.manifest.json"], label="critic_v2.manifest.json")
    expected_w_sha = _validate_sha_hex(manifest.get("weights_sha256"), label="critic_v2.manifest.weights_sha256")
    actual_w_sha = file_shas["critic_v2.weights.bin"]
    if actual_w_sha != expected_w_sha:
        raise ModelLoadError(f"critic_manifest_weights_mismatch:{actual_w_sha}!={expected_w_sha}")
    model = MultiTaskCellCriticV2Model.from_canonical_bytes(
        raw_files["critic_v2.weights.bin"],
        precision=str(manifest.get("precision", "fp32")),
    )
    if model.sha256() != actual_w_sha:
        raise ModelLoadError("critic_model_roundtrip_sha_mismatch")
    return model, manifest


class ModelBundleLoader:
    """Read-only, fail-closed loader verifying Registry `state.json` and artifact SHA-256 digests."""

    def __init__(
        self,
        registry_root: Path | str,
        *,
        policy: ModelLoadPolicy | None = None,
        models_subdir: str = "models",
    ) -> None:
        self.registry_root = Path(registry_root)
        self.policy = policy if policy is not None else ModelLoadPolicy()
        self.models_subdir = models_subdir

    def _load_state(self, root_resolved: Path) -> dict[str, Any]:
        state_path = _safe_join(self.registry_root, root_resolved, "state.json", label="state")
        if not state_path.is_file():
            raise ModelLoadError(f"missing_registry_state:{state_path}")
        state = _decode_json_dict(state_path.read_bytes(), label="state.json")
        if state.get("v") != 1:
            raise ModelLoadError(f"unsupported_state_version:{state.get('v')}")
        epoch = state.get("catalog_epoch")
        if type(epoch) is not int or epoch < self.policy.min_catalog_epoch:
            raise ModelLoadError(f"catalog_epoch_rejected:{epoch}<{self.policy.min_catalog_epoch}")
        if not isinstance(state.get("catalog"), Mapping):
            raise ModelLoadError("invalid_state_catalog")
        return state

    def _models_root(self, root_resolved: Path) -> Path:
        if not self.models_subdir:
            return self.registry_root
        cand = _safe_join(self.registry_root, root_resolved, self.models_subdir, label="models_dir")
        return cand if cand.is_dir() else self.registry_root

    def _load_catalog_entry(
        self,
        state: Mapping[str, Any],
        models_root: Path,
        root_resolved: Path,
        catalog_key: str,
    ) -> tuple[dict[str, Any], dict[str, bytes], dict[str, str]]:
        catalog: Mapping[str, Any] = state["catalog"]
        if catalog_key not in catalog or not isinstance(catalog[catalog_key], Mapping):
            raise ModelLoadError(f"unknown_catalog_key:{catalog_key}")
        entry = catalog[catalog_key]
        if _is_entry_revoked(state, catalog_key, entry):
            raise ModelLoadError(f"version_revoked:{catalog_key}")
        engine = _validate_component(str(entry.get("engine") or ""), label="engine")
        task = _validate_component(str(entry.get("task") or ""), label="task")
        version = _validate_sha_hex(entry.get("version"), label=f"{catalog_key}.version")
        folder = _safe_join(models_root, root_resolved, engine, task, version, label="version_dir")
        manifest_path = _safe_join(folder, root_resolved, "manifest.json", label="manifest")
        manifest_bytes = _read_verified_file(
            manifest_path, version, root_resolved, label=f"{catalog_key}/manifest.json"
        )
        manifest = _decode_json_dict(manifest_bytes, label=f"{catalog_key}/manifest.json")
        if manifest.get("v") != 1 or manifest.get("engine") != engine or manifest.get("task") != task:
            raise ModelLoadError(f"manifest_identity_mismatch:{catalog_key}")
        if _is_entry_revoked(state, catalog_key, entry, manifest):
            raise ModelLoadError(f"version_revoked:{catalog_key}")
        admission = str(manifest.get("admission") or "")
        if admission not in self.policy.effective_admissions():
            raise ModelLoadError(f"admission_rejected:{catalog_key}:{admission}")
        files_map = manifest.get("files")
        if not isinstance(files_map, Mapping) or not files_map:
            raise ModelLoadError(f"empty_manifest_files:{catalog_key}")
        raw_files: dict[str, bytes] = {}
        file_shas: dict[str, str] = {}
        for fname, digest in sorted(files_map.items()):
            expected = _validate_sha_hex(digest, label=f"{catalog_key}/{fname}")
            fpath = _safe_join(folder, root_resolved, str(fname), label="artifact")
            raw_files[str(fname)] = _read_verified_file(fpath, expected, root_resolved, label=f"{catalog_key}/{fname}")
            file_shas[str(fname)] = expected
        return manifest, raw_files, file_shas

    def read_catalog_epoch(self) -> int:
        """Read and validate `catalog_epoch` from `state.json` without loading model weights."""
        if self.registry_root.is_symlink() or not self.registry_root.is_dir():
            raise ModelLoadError(f"invalid_registry_root:{self.registry_root}")
        state = self._load_state(self.registry_root.resolve())
        return int(state["catalog_epoch"])

    def load_bundle(
        self,
        catalog_keys: Sequence[str] | None = None,
        *,
        required_artifacts: Iterable[str] | None = None,
    ) -> VerifiedModelBundle:
        """Load and verify all selected catalog versions and return typed runtime payloads."""
        if self.registry_root.is_symlink() or not self.registry_root.is_dir():
            raise ModelLoadError(f"invalid_registry_root:{self.registry_root}")
        root_resolved = self.registry_root.resolve()
        state = self._load_state(root_resolved)
        models_root = self._models_root(root_resolved)
        keys = _select_catalog_keys(
            state,
            catalog_keys,
            resolve_rollout_active=self.policy.resolve_rollout_active,
        )
        if self.policy.require_non_empty_catalog and not keys:
            raise ModelLoadError("empty_registry_catalog")

        loaded_versions: dict[str, dict[str, Any]] = {}
        artifact_shas: dict[str, str] = {}
        payloads: dict[str, Any] = {}
        critic_model: MultiTaskCellCriticV2Model | None = None
        critic_manifest: dict[str, Any] | None = None

        for key in keys:
            manifest, raw_files, file_shas = self._load_catalog_entry(state, models_root, root_resolved, key)
            loaded_versions[key] = {
                "engine": manifest["engine"],
                "task": manifest["task"],
                "version": state["catalog"][key]["version"],
                "admission": manifest["admission"],
                "lineage": manifest.get("lineage", ""),
                "files": dict(file_shas),
            }
            if "critic_v2.weights.bin" in raw_files:
                critic_model, critic_manifest = _load_critic_pair(raw_files, file_shas)
                artifact_shas["critic_v2.weights.bin"] = file_shas["critic_v2.weights.bin"]
                artifact_shas["critic_v2.manifest.json"] = file_shas["critic_v2.manifest.json"]
            for fname, field_name in JSON_ARTIFACT_FIELDS.items():
                if fname in raw_files:
                    payloads[field_name] = _decode_json_dict(raw_files[fname], label=fname)
                    artifact_shas[fname] = file_shas[fname]

        req = frozenset(required_artifacts) if required_artifacts is not None else self.policy.required_artifacts
        missing = sorted(req - set(artifact_shas.keys()))
        if missing:
            raise ModelLoadError(f"missing_required_artifacts:{','.join(missing)}")

        return VerifiedModelBundle(
            registry_root=root_resolved,
            catalog_epoch=int(state["catalog_epoch"]),
            loaded_versions=loaded_versions,
            artifact_shas=artifact_shas,
            critic_v2=critic_model,
            critic_v2_manifest=critic_manifest,
            tsr_edge_model=payloads.get("tsr_edge_model"),
            meta_scorer=payloads.get("meta_scorer"),
            post_calibrator=payloads.get("post_calibrator"),
            certificates=payloads.get("certificates"),
            cascade_calibration=payloads.get("cascade_calibration"),
        )


class ReloadableModelBundle:
    """Thread-safe, epoch-checked cache around `ModelBundleLoader` (fail-closed on reload failure)."""

    def __init__(
        self,
        loader: ModelBundleLoader,
        *,
        catalog_keys: Sequence[str] | None = None,
        required_artifacts: Iterable[str] | None = None,
    ) -> None:
        self.loader = loader
        self.catalog_keys = tuple(catalog_keys) if catalog_keys is not None else None
        self.required_artifacts = frozenset(required_artifacts) if required_artifacts is not None else None
        self._lock = threading.Lock()
        self._bundle: VerifiedModelBundle | None = None
        self._epoch: int | None = None

    def get(self) -> VerifiedModelBundle:
        with self._lock:
            try:
                epoch = self.loader.read_catalog_epoch()
                if self._bundle is not None and self._epoch == epoch:
                    return self._bundle
                bundle = self.loader.load_bundle(
                    catalog_keys=self.catalog_keys,
                    required_artifacts=self.required_artifacts,
                )
            except Exception:
                self._bundle = None
                self._epoch = None
                raise
            self._bundle = bundle
            self._epoch = bundle.catalog_epoch
            return bundle


__all__ = [
    "DEFAULT_ALLOWED_ADMISSIONS",
    "JSON_ARTIFACT_FIELDS",
    "KNOWN_MODEL_ARTIFACTS",
    "MODEL_SILVER_SHADOW_ADMISSION",
    "ModelBundleLoader",
    "ModelLoadError",
    "ModelLoadPolicy",
    "ReloadableModelBundle",
    "SYNTHETIC_SHADOW_ADMISSION",
    "VerifiedModelBundle",
]
