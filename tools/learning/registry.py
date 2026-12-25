"""Model versions, DAG lineage, family-level Exact Unlearning rollback, and GPU-gated routing."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import json

from adapters.wire import require, sha

from .store import artifact, component, verified


@dataclass(frozen=True)
class Version:
    engine: str
    task: str
    version: str

    def path(self, root):
        return (
            root
            / component(self.engine)
            / component(self.task)
            / component(self.version)
        )


ADMISSIONS = frozenset({"synthetic-shadow", "reviewed-shadow"})
_OUTPUT_BY_OPERATION = {
    "read": "lexeme",
    "locate": "box",
    "comma": "probability",
    "critic_v2": "critic_v2",
}


class Registry:
    def __init__(self, root, authority, datasets):
        self.root = root
        self.authority = authority
        self.datasets = datasets
        self.disabled = set()

    def register(
        self,
        engine,
        task,
        files,
        contract,
        lineage,
        license_id,
        source,
        parents=(),
        run=None,
    ):
        require(source and license_id and lineage, "origin")
        is_lora_child = "lora" in str(lineage).lower()
        for p in parents:
            p_meta, _ = self.resolve(p)
            if is_lora_child and "lora" in str(p_meta.get("lineage", "")).lower():
                raise ValueError("lora_on_lora_forbidden")
        admission = "synthetic-shadow"
        if run:
            manifest = self.authority.open(self.datasets[run["dataset"]])
            cohorts = manifest.get("cohorts", ["synthetic"])
            admission = "synthetic-shadow" if cohorts == ["synthetic"] else "reviewed-shadow"
        item = {
            "v": 1,
            "engine": engine,
            "task": task,
            "contract": contract,
            "lineage": lineage,
            "license": license_id,
            "source": source,
            "parents": [vars(p) for p in parents],
            "run": run,
            "admission": admission,
        }
        folder = artifact(self.root / component(engine) / component(task), item, files)
        return Version(engine, task, folder.name)

    def _manifest(self, version):
        folder = version.path(self.root)
        require(folder.resolve() == folder, "unsafe model")
        meta = json.loads(
            verified(folder / "manifest.json", version.version).read_bytes()
        )
        require(
            (meta["engine"], meta["task"], meta["v"])
            == (version.engine, version.task, 1)
            and meta["admission"] in ADMISSIONS,
            "incompatible version",
        )
        return meta

    def _row_family(self, row: dict) -> str | None:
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

    def impacted_by_family(self, family_ids: Iterable[str], catalog) -> list[str]:
        """Find every catalog model whose dataset or DAG ancestors include any `family_id`."""
        target_fams = {str(f) for f in family_ids if f}
        if not target_fams:
            return []
        affected_datasets: set[str] = set()
        for digest, path in self.datasets.items():
            raw = verified(path / "manifest.json", digest).read_bytes()
            if any(self._row_family(row) in target_fams for row in json.loads(raw)["rows"]):
                affected_datasets.add(digest)

        def depends(version, trail=()):
            require(version not in trail, "cycle")
            meta = self._manifest(version)
            if meta["run"] and meta["run"]["dataset"] in affected_datasets:
                return True
            return any(depends(Version(**p), (*trail, version)) for p in meta["parents"])

        return sorted(k for k, version in catalog.items() if depends(version))

    def impacted(self, target, catalog):
        """Audit DAG metadata by `family_id` (resolving from `grant`, `grant_id`, or `family_id`)."""
        families = self.resolve_families(target)
        return self.impacted_by_family(families, catalog)

    def disable(self, target, catalog):
        """Mark every model depending on `target`'s `family_id`(s) as disabled."""
        names = self.impacted(target, catalog)
        for name in names:
            self.disabled.add(catalog[name])
        return names

    def rollback(self, version, catalog):
        """Walk the DAG recursively to the nearest clean, resolvable ancestor (`v0`)."""
        del catalog
        visited: set[Version] = set()
        queue = list(Version(**p) for p in self._manifest(version)["parents"])
        while queue:
            candidate = queue.pop(0)
            if candidate in visited:
                continue
            visited.add(candidate)
            try:
                self.resolve(candidate)
                return candidate
            except (ValueError, KeyError, FileNotFoundError):
                try:
                    meta = self._manifest(candidate)
                except (ValueError, KeyError, FileNotFoundError):
                    continue
                for gp in meta["parents"]:
                    queue.append(Version(**gp))
        raise ValueError("no safe parent")

    def resolve(self, version, trail=()):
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
                manifest["processor"] == run["processor"]
                and manifest["purpose"] == expected_purpose,
                "wrong grant",
            )
        return meta, {
            k: verified(folder / component(k), digest)
            for k, digest in meta["files"].items()
        }

    def choose(self, policy, operation, address, budget):
        region = sha(address)
        require(budget["allow"] and region in budget["allow"], "access")
        require(
            budget["placement"] == "local"
            or (budget["placement"] == "worker" and budget["remote_grant"]),
            "placement",
        )
        require(budget["online"], "offline")
        for key, reason in [
            (("region", operation, region), "region"),
            (("document", operation, address["rev"]), "document"),
            (("operation", operation), "operation"),
        ]:
            if key in policy:
                break
        else:
            raise ValueError("no route")
        version = policy[key]
        c = self._manifest(version)["contract"]
        require(
            c["operation"] == operation
            and c["input"] == "RGB8"
            and c["schema"] == 1
            and c["output"] == _OUTPUT_BY_OPERATION.get(operation),
            "incompatible operation",
        )
        gpu_ok = (c["gpu"] is False) or (c["gpu"] is True and bool(budget.get("gpu_allowed", False)))
        require(
            all(
                type(c[k]) is int and 0 <= c[k] <= budget[k]
                for k in ("memory_mib", "cpu_ms", "usd8")
            )
            and gpu_ok,
            "limit",
        )
        meta, files = self.resolve(version)
        profile = sha([[list(k), vars(v)] for k, v in sorted(policy.items())])
        return {
            "address": address,
            "method": vars(version),
            "contract": c,
            "reason": reason,
            "profile": profile,
            "placement": budget["placement"],
            "lineage": meta["lineage"],
        }, files
