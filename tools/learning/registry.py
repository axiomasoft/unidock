"""Model versions and task contracts. Consumers pass pinned IDs, never mutable 'latest'."""

import json
from dataclasses import dataclass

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
        for p in parents:
            self.resolve(p)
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

    def impacted(self, grant, catalog):
        """Audit immutable metadata after revocation, without reopening any crops or weights."""
        affected = set()
        for digest, path in self.datasets.items():
            raw = verified(path / "manifest.json", digest).read_bytes()
            if any(
                row["grant"] == grant or row.get("grant_id") == grant
                for row in json.loads(raw)["rows"]
            ):
                affected.add(digest)

        def depends(version, trail=()):
            require(version not in trail, "cycle")
            meta = self._manifest(version)
            if meta["run"] and meta["run"]["dataset"] in affected:
                return True
            return any(
                depends(Version(**p), (*trail, version)) for p in meta["parents"]
            )

        return sorted(k for k, version in catalog.items() if depends(version))

    def disable(self, grant, catalog):
        """Marks every model depending on `grant` as disabled in this registry instance."""
        names = self.impacted(grant, catalog)
        for name in names:
            self.disabled.add(catalog[name])
        return names

    def rollback(self, version, catalog):
        """Returns the first resolvable parent version, failing closed if none is safe."""
        meta = self._manifest(version)
        for parent in meta["parents"]:
            candidate = Version(**parent)
            try:
                self.resolve(candidate)
                return candidate
            except (ValueError, KeyError, FileNotFoundError):
                continue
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
        # Check the small authenticated contract before opening large weights or datasets.
        c = self._manifest(version)["contract"]
        require(
            c["operation"] == operation
            and c["input"] == "RGB8"
            and c["schema"] == 1
            and c["output"]
            == {"read": "lexeme", "locate": "box", "comma": "probability"}.get(
                operation
            ),
            "incompatible operation",
        )
        require(
            all(
                type(c[k]) is int and 0 <= c[k] <= budget[k]
                for k in ("memory_mib", "cpu_ms", "usd8")
            )
            and c["gpu"] is False,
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
