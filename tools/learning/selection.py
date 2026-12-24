"""Admission is separate from review. This trial accepts only attested synthetic sources."""

import json
import time
from collections import Counter

from adapters.wire import require, sha

from .store import artifact, component, verified


class Authority:
    def __init__(self, records, permissions, origins, journal, originals):
        self.records = records
        self.permissions = permissions
        self.origins = origins
        partition(origins)
        self.journal = journal
        self.originals = originals
        self.denied = set()

    def revoked(self):
        return {r["key"] for r in self.journal.verify() if r["kind"] == "grant.revoked"}

    def check(self, issue, purpose, processor, revoked):
        record = self.records[issue]
        require(record["purpose"] == purpose, "purpose")
        require(
            record["state"] == "fixed"
            and record["author"] != record["reviewer"]
            and record["proof"]
            == sha(
                [record["reviewer"], record["target"], record["basis"], record["label"]]
            ),
            "unverified",
        )
        key = sha([issue, purpose, processor])
        grant = self.permissions.get(key)
        require(
            grant
            and grant["record"] == sha(record)
            and grant["scope"] == [issue, purpose, processor]
            and grant["issuer"],
            "permission",
        )
        require(
            key not in revoked and time.time() < grant["expires"], "expired or revoked"
        )
        for b in record["basis"]:
            origin = self.origins.get(b["original"])
            require(
                origin
                and origin["cohort"] == "synthetic"
                and origin["family"] == record["family"]
                and origin["split"] == record["split"]
                and origin["address"] == sha(b),
                "origin",
            )
            require(b["original"] not in self.denied, "access")
            original = self.originals / component(b["original"]) / "page.png"
            require(
                original.resolve() == original and original.is_file(), "missing basis"
            )
            verified(original, b["original"])
        require(record["target"] in record["basis"], "target")
        return key

    def recheck(self, manifest):
        partition(self.origins)
        revoked = self.revoked()
        require(manifest["v"] == 1 and manifest["rows"], "empty")
        seen = set()
        for row in manifest["rows"]:
            issue = row["issue"]
            require(
                issue not in seen
                and row["split"] in ("train", "validation")
                and row["file"] == component(issue) + ".png"
                and all(row[k] == v for k, v in self.records[issue].items()),
                "changed record",
            )
            seen.add(issue)
            require(
                row["grant"]
                == self.check(
                    issue, manifest["purpose"], manifest["processor"], revoked
                )
                and row["record"] == sha(self.records[issue]),
                "changed basis",
            )

    def export(self, root, purpose, processor, resolve, *, interrupt=False):
        skipped = Counter()
        rows = []
        files = {}
        revoked = self.revoked()
        for issue, r in sorted(self.records.items()):
            try:
                grant = self.check(issue, purpose, processor, revoked)
                require(r["split"] in ("train", "validation"), "reserved")
                for basis in r["basis"]:
                    raw = resolve(basis)
                    require(sha(raw) == basis["crop_sha"], "crop")
                name = component(issue) + ".png"
                files[name] = resolve(r["target"])
                require(sha(files[name]) == r["target"]["crop_sha"], "crop")
                rows.append(
                    dict(issue=issue, record=sha(r), grant=grant, file=name, **r)
                )
            except (ValueError, FileNotFoundError) as e:
                files.pop(issue + ".png", None)
                skipped[
                    "missing basis" if isinstance(e, FileNotFoundError) else str(e)
                ] += 1
        meta = {
            "v": 1,
            "purpose": purpose,
            "processor": processor,
            "rows": rows,
            "seed": 20261224,
        }
        self.recheck(meta)
        folder = artifact(
            root / component(purpose) / component(processor),
            meta,
            files,
            interrupt=interrupt,
        )
        return folder, skipped

    def open(self, folder):
        raw = verified(folder / "manifest.json", folder.name).read_bytes()
        manifest = json.loads(raw)
        self.recheck(manifest)
        require(
            manifest["files"]
            == {r["file"]: r["target"]["crop_sha"] for r in manifest["rows"]},
            "crop inventory",
        )
        require(
            {p.name for p in folder.iterdir()} == {"manifest.json", *manifest["files"]},
            "unlisted files",
        )
        for name, digest in manifest["files"].items():
            verified(folder / component(name), digest)
        return manifest


def partition(origins):
    """An entire family, including versions and template siblings, has exactly one owner."""
    groups = {}
    for source in origins.values():
        assignment = source["cohort"], source["split"]
        require(
            source["family"]
            and groups.setdefault(source["family"], assignment) == assignment,
            "family overlap",
        )
    return Counter(split for _, split in groups.values())
