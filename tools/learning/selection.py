"""Admission is separate from review. Only attested training cohorts (synthetic/development) are allowed."""

import json
import time
from collections import Counter

from adapters.wire import require, sha

from .cohort_guard import ALLOWED_TRAINING_COHORTS
from .store import artifact, component, verified


class Authority:
    def __init__(
        self,
        records,
        permissions,
        origins,
        journal,
        originals,
        *,
        cohorts=ALLOWED_TRAINING_COHORTS,
        clock=time.time,
    ):
        require(cohorts and frozenset(cohorts) <= ALLOWED_TRAINING_COHORTS, "cohorts")
        self.records = records
        self.permissions = permissions
        self.origins = origins
        partition(origins)
        self.journal = journal
        self.originals = originals
        self.cohorts = frozenset(cohorts)
        self.clock = clock
        self.denied = set()

    def revoked(self):
        return {r["key"] for r in self.journal.verify() if r["kind"] == "grant.revoked"}

    def revoked_families(self):
        """Return every `family_id` tainted by any revocation event (grant, grant_id, or family)."""
        events = [r for r in self.journal.verify() if r["kind"] == "grant.revoked"]
        tainted_keys = {r["key"] for r in events}
        tainted_grant_ids = {r["grant_id"] for r in events if r.get("grant_id")}
        families = {r["family"] for r in events if r.get("family")}
        if not tainted_keys and not tainted_grant_ids:
            return families
        for key, grant in self.permissions.items():
            if key not in tainted_keys and grant.get("grant_id") not in tainted_grant_ids:
                continue
            scope = grant.get("scope") or ()
            if len(scope) < 3:
                continue
            rec = self.records.get(scope[0])
            if rec is not None and rec.get("purpose") == scope[1] and rec.get("family"):
                families.add(rec["family"])
        return families

    def check(self, issue, purpose, processor, revoked, revoked_fams=None):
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
        tainted_fams = self.revoked_families() if revoked_fams is None else revoked_fams
        require(
            key not in revoked
            and record["family"] not in tainted_fams
            and self.clock() < grant["expires"],
            "expired or revoked",
        )
        for b in record["basis"]:
            origin = self.origins.get(b["original"])
            require(
                origin
                and origin["cohort"] in self.cohorts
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
        revoked_fams = self.revoked_families()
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
                    issue, manifest["purpose"], manifest["processor"], revoked, revoked_fams
                )
                and row["record"] == sha(self.records[issue]),
                "changed basis",
            )

    def export(self, root, purpose, processor, resolve, *, interrupt=False):
        skipped = Counter()
        rows = []
        files = {}
        revoked = self.revoked()
        revoked_fams = self.revoked_families()
        for issue, r in sorted(self.records.items()):
            try:
                grant = self.check(issue, purpose, processor, revoked, revoked_fams)
                require(r["split"] in ("train", "validation"), "reserved")
                for basis in r["basis"]:
                    raw = resolve(basis)
                    require(sha(raw) == basis["crop_sha"], "crop")
                name = component(issue) + ".png"
                files[name] = resolve(r["target"])
                require(sha(files[name]) == r["target"]["crop_sha"], "crop")
                row_entry = dict(issue=issue, record=sha(r), grant=grant, file=name, **r)
                grant_obj = self.permissions.get(grant) or {}
                if "grant_id" in grant_obj:
                    row_entry["grant_id"] = grant_obj["grant_id"]
                rows.append(row_entry)
            except (ValueError, FileNotFoundError) as e:
                files.pop(issue + ".png", None)
                skipped[
                    "missing basis" if isinstance(e, FileNotFoundError) else str(e)
                ] += 1
        meta = {
            "v": 1,
            "purpose": purpose,
            "processor": processor,
            "cohorts": sorted(
                {self.origins[b["original"]]["cohort"] for r in rows for b in r["basis"]}
            ),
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
