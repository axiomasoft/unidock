"""Model versions, DAG lineage, persisted revocations, provenance attestation, and routing."""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.wire import require, sha

from .cohort_guard import ALL_ADMISSIONS, classify_dataset_admission
from .io_utils import atomic_write_json
from .provenance import (
    collect_runtime_provenance,
    sign_manifest_attestation,
    verify_manifest_attestation,
)
from .store import artifact, component, verified

ADMISSIONS = ALL_ADMISSIONS
_OUTPUT_BY_OPERATION: dict[str, str] = {
    "read": "lexeme",
    "locate": "box",
    "comma": "probability",
    "critic_v2": "critic_v2",
    "tsr_edges": "edge_weights",
    "calibrate": "calibration_bundle",
}


@dataclass(frozen=True)
class Version:
    engine: str
    task: str
    version: str

    def path(self, root: Path) -> Path:
        return Path(root) / component(self.engine) / component(self.task) / component(self.version)

    def to_dict(self) -> dict[str, str]:
        return {"engine": self.engine, "task": self.task, "version": self.version}


def _default_state_path(root: Path) -> Path:
    return (root.parent / "state.json") if root.name == "models" else (root / "state.json")


__all__ = [
    "ADMISSIONS",
    "Registry",
    "Version",
    "collect_runtime_provenance",
    "sign_manifest_attestation",
    "verify_manifest_attestation",
]


@contextmanager
def workspace_writer(workspace: Path | str) -> Iterator[None]:
    """Serialize read-modify-replace across writers on the directory, not the replaced inode."""
    path = Path(workspace)
    path.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


class Registry:
    def __init__(
        self,
        root: Path | str,
        authority: Any,
        datasets: Mapping[str, Path],
        *,
        state_path: Path | str | None = None,
    ) -> None:
        self.root = Path(root)
        self.authority = authority
        self.datasets = dict(datasets)
        self.state_path = Path(state_path) if state_path is not None else _default_state_path(self.root)
        self.disabled: set[Version] = set()
        self._load_disabled_from_state()

    def _load_disabled_from_state(self) -> None:
        if not self.state_path.is_file() or self.state_path.is_symlink():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, Mapping):
            return
        for item in data.get("disabled_versions") or ():
            if isinstance(item, Mapping) and item.get("engine") and item.get("task") and item.get("version"):
                self.disabled.add(Version(str(item["engine"]), str(item["task"]), str(item["version"])))
        for entry in (data.get("catalog") or {}).values():
            if not isinstance(entry, Mapping):
                continue
            is_rev = (
                entry.get("revoked") is True
                or entry.get("disabled") is True
                or str(entry.get("status") or "").lower() in ("disabled", "revoked")
            )
            if is_rev and entry.get("engine") and entry.get("task") and entry.get("version"):
                self.disabled.add(Version(str(entry["engine"]), str(entry["task"]), str(entry["version"])))

    def _persist_revocations(
        self,
        *,
        catalog: Mapping[str, Version] | None = None,
        disabled_keys: Iterable[str] = (),
        rollbacks: Mapping[str, Version] | None = None,
        catalog_epoch: int | None = None,
    ) -> None:
        with workspace_writer(self.state_path.parent):
            self._write_revocations(catalog, tuple(disabled_keys), rollbacks, catalog_epoch)

    def _write_revocations(
        self,
        catalog: Mapping[str, Version] | None,
        disabled_keys: tuple[str, ...],
        rollbacks: Mapping[str, Version] | None,
        catalog_epoch: int | None,
    ) -> None:
        if self.state_path.is_file() and not self.state_path.is_symlink():
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        else:
            state = {
                "v": 1,
                "catalog_epoch": 1,
                "datasets": {k: str(v) for k, v in sorted(self.datasets.items())},
                "catalog": {},
                "disabled_versions": [],
                "revoked_versions": [],
                "rollouts": {},
            }
        before = (state.get("disabled_versions"), state.get("revoked_versions"))
        disabled_triples = {(v.engine, v.task, v.version): v.to_dict() for v in self.disabled}
        for existing in state.get("disabled_versions") or ():
            if (
                isinstance(existing, Mapping)
                and existing.get("engine")
                and existing.get("task")
                and existing.get("version")
            ):
                key = (str(existing["engine"]), str(existing["task"]), str(existing["version"]))
                disabled_triples.setdefault(key, {"engine": key[0], "task": key[1], "version": key[2]})
        state["disabled_versions"] = [disabled_triples[k] for k in sorted(disabled_triples)]

        revoked_tokens = {str(x) for x in (state.get("revoked_versions") or ()) if isinstance(x, str)}
        revoked_tokens.update(str(k) for k in disabled_keys)
        for v in self.disabled:
            revoked_tokens.add(v.version)
            revoked_tokens.add(f"{v.engine}/{v.task}/{v.version}")
        state["revoked_versions"] = sorted(revoked_tokens)

        cat_raw: dict[str, dict[str, Any]] = dict(state.get("catalog") or {})
        if catalog is not None:
            for name, ver in catalog.items():
                prev = cat_raw.get(name)
                if not isinstance(prev, Mapping) or prev.get("version") != ver.version:
                    cat_raw[name] = ver.to_dict()
        rb_map = dict(rollbacks or {})
        for name, entry in list(cat_raw.items()):
            if not isinstance(entry, Mapping):
                continue
            triple = (str(entry.get("engine") or ""), str(entry.get("task") or ""), str(entry.get("version") or ""))
            if name in disabled_keys or triple in disabled_triples:
                updated = dict(entry)
                updated["status"] = "revoked"
                updated["revoked"] = True
                updated["disabled"] = True
                if name in rb_map:
                    updated["rolled_back_to"] = rb_map[name].version
                cat_raw[name] = updated
        state["catalog"] = cat_raw
        changed = before != (state["disabled_versions"], state["revoked_versions"])
        state["catalog_epoch"] = max(int(state.get("catalog_epoch", 1)) + int(changed), catalog_epoch or 1)
        atomic_write_json(self.state_path, state)

    def register(
        self,
        engine: str,
        task: str,
        files: Mapping[str, bytes],
        contract: Mapping[str, Any],
        lineage: str,
        license_id: str,
        source: str,
        parents: Iterable[Version] = (),
        run: Mapping[str, Any] | None = None,
        *,
        admission: str | None = None,
        provenance: Mapping[str, Any] | None = None,
        hyperparams: Mapping[str, Any] | None = None,
        metrics_summary: Mapping[str, Any] | None = None,
        trainer_spec_sha256: str | None = None,
        eval_report_sha256: str | None = None,
        signing_key_pem: str | None = None,
        key_id: str | None = None,
    ) -> Version:
        require(source and license_id and lineage, "origin")
        is_lora_child = "lora" in str(lineage).lower()
        parent_list = tuple(parents)
        for p in parent_list:
            p_meta, _ = self.resolve(p)
            if is_lora_child and "lora" in str(p_meta.get("lineage", "")).lower():
                raise ValueError("lora_on_lora_forbidden")
        if run:
            manifest = self.authority.open(self.datasets[run["dataset"]])
            resolved_admission = classify_dataset_admission(manifest)
        elif admission is not None:
            require(admission in ADMISSIONS, "invalid admission")
            resolved_admission = admission
        else:
            resolved_admission = "synthetic-shadow"

        item: dict[str, Any] = {
            "v": 1,
            "engine": engine,
            "task": task,
            "contract": dict(contract),
            "lineage": lineage,
            "license": license_id,
            "source": source,
            "parents": [v.to_dict() for v in parent_list],
            "run": dict(run) if run is not None else None,
            "admission": resolved_admission,
            "provenance": collect_runtime_provenance(
                trainer_spec_sha256=trainer_spec_sha256,
                hyperparams=hyperparams,
                metrics_summary=metrics_summary,
                eval_report_sha256=eval_report_sha256,
                extra=provenance,
            ),
        }
        if signing_key_pem is not None:
            files_map = {k: sha(v) for k, v in files.items()}
            item["attestation"] = sign_manifest_attestation(
                {**item, "files": files_map},
                signing_key_pem,
                key_id=key_id,
            )
        folder = artifact(self.root / component(engine) / component(task), item, files)
        return Version(engine, task, folder.name)

    def _manifest(self, version: Version) -> dict[str, Any]:
        folder = version.path(self.root)
        require(folder.resolve() == folder, "unsafe model")
        meta = json.loads(verified(folder / "manifest.json", version.version).read_bytes())
        require(
            (meta["engine"], meta["task"], meta["v"]) == (version.engine, version.task, 1)
            and meta["admission"] in ADMISSIONS,
            "incompatible version",
        )
        return meta

    def _row_family(self, row: Mapping[str, Any]) -> str | None:
        fam = row.get("family_id") or row.get("family")
        return str(fam) if fam else None

    def resolve_families(self, target: str) -> tuple[str, ...]:
        """Resolve all `family_id` values associated with a `grant`, `grant_id`, or `family_id`."""
        families: set[str] = set()
        for digest, path in self.datasets.items():
            raw = verified(path / "manifest.json", digest).read_bytes()
            for row in json.loads(raw)["rows"]:
                fam = self._row_family(row)
                if not fam:
                    continue
                if row.get("grant") == target or row.get("grant_id") == target or fam == target:
                    families.add(fam)
        return tuple(sorted(families))

    def impacted_by_family(self, family_ids: Iterable[str], catalog: Mapping[str, Version]) -> list[str]:
        """Find every catalog model whose dataset or DAG ancestors include any `family_id`."""
        target_fams = {str(f) for f in family_ids if f}
        if not target_fams:
            return []
        affected_datasets: set[str] = set()
        for digest, path in self.datasets.items():
            raw = verified(path / "manifest.json", digest).read_bytes()
            if any(self._row_family(row) in target_fams for row in json.loads(raw)["rows"]):
                affected_datasets.add(digest)

        def depends(version: Version, trail: tuple[Version, ...] = ()) -> bool:
            require(version not in trail, "cycle")
            meta = self._manifest(version)
            if meta["run"] and meta["run"]["dataset"] in affected_datasets:
                return True
            return any(depends(Version(**p), (*trail, version)) for p in meta["parents"])

        return sorted(k for k, version in catalog.items() if depends(version))

    def impacted(self, target: str, catalog: Mapping[str, Version]) -> list[str]:
        """Audit DAG metadata by `family_id` (resolving from `grant`, `grant_id`, or `family_id`)."""
        families = self.resolve_families(target)
        return self.impacted_by_family(families, catalog)

    def disable(self, target: str, catalog: Mapping[str, Version]) -> list[str]:
        """Mark every model depending on `target`'s `family_id`(s) as disabled and persist to state.json."""
        names = self.impacted(target, catalog)
        for name in names:
            self.disabled.add(catalog[name])
        if names:
            self._persist_revocations(catalog=catalog, disabled_keys=names)
        return names

    def rollback(self, version: Version, catalog: Mapping[str, Version]) -> Version:
        """Walk the DAG recursively to the nearest clean, resolvable ancestor (`v0`) and persist tombstone."""
        visited: set[Version] = set()
        queue = [Version(**p) for p in self._manifest(version)["parents"]]
        while queue:
            candidate = queue.pop(0)
            if candidate in visited:
                continue
            visited.add(candidate)
            try:
                self.resolve(candidate)
                self.disabled.add(version)
                matched_keys = [k for k, v in catalog.items() if v == version]
                rollbacks = {k: candidate for k in matched_keys}
                self._persist_revocations(
                    catalog=catalog,
                    disabled_keys=matched_keys,
                    rollbacks=rollbacks,
                )
                return candidate
            except (ValueError, KeyError, FileNotFoundError):
                try:
                    meta = self._manifest(candidate)
                except (ValueError, KeyError, FileNotFoundError):
                    continue
                for gp in meta["parents"]:
                    queue.append(Version(**gp))
        raise ValueError("no safe parent")

    def resolve(self, version: Version, trail: tuple[Version, ...] = ()) -> tuple[dict[str, Any], dict[str, Path]]:
        require(version not in trail and version not in self.disabled, "disabled")
        meta = self._manifest(version)
        folder = version.path(self.root)
        for parent in meta["parents"]:
            self.resolve(Version(**parent), (*trail, version))
        if run := meta["run"]:
            data = self.datasets[run["dataset"]]
            require(data.name == run["dataset"], "dataset version")
            manifest = self.authority.open(data)
            expected_purpose = run.get("purpose", "general")
            require(
                manifest["processor"] == run["processor"] and manifest["purpose"] == expected_purpose,
                "wrong grant",
            )
        return meta, {k: verified(folder / component(k), digest) for k, digest in meta["files"].items()}

    def _allowed_outputs(self) -> dict[str, str]:
        from .trainers.registry import default_trainer_registry

        out = dict(_OUTPUT_BY_OPERATION)
        out.update(default_trainer_registry().output_by_operation())
        return out

    def choose(
        self,
        policy: Mapping[tuple[Any, ...], Version],
        operation: str,
        address: Mapping[str, Any],
        budget: Mapping[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Path]]:
        region = sha(address)
        require(budget["allow"] and region in budget["allow"], "access")
        require(
            budget["placement"] == "local" or (budget["placement"] == "worker" and budget["remote_grant"]),
            "placement",
        )
        require(budget["online"], "offline")
        selected_reason = ""
        for key, reason in [
            (("region", operation, region), "region"),
            (("document", operation, address["rev"]), "document"),
            (("operation", operation), "operation"),
        ]:
            if key in policy:
                selected_reason = reason
                break
        else:
            raise ValueError("no route")
        version = policy[key]
        c = self._manifest(version)["contract"]
        require(
            c["operation"] == operation
            and c["input"] == "RGB8"
            and c["schema"] == 1
            and c["output"] == self._allowed_outputs().get(operation),
            "incompatible operation",
        )
        gpu_ok = (c["gpu"] is False) or (c["gpu"] is True and bool(budget.get("gpu_allowed", False)))
        require(
            all(type(c[k]) is int and 0 <= c[k] <= budget[k] for k in ("memory_mib", "cpu_ms", "usd8")) and gpu_ok,
            "limit",
        )
        meta, files = self.resolve(version)
        profile = sha([[list(k), v.to_dict()] for k, v in sorted(policy.items())])
        return {
            "address": address,
            "method": version.to_dict(),
            "contract": c,
            "reason": selected_reason,
            "profile": profile,
            "placement": budget["placement"],
            "lineage": meta["lineage"],
        }, files
