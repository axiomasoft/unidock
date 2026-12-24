"""Reopen the local signed-18 journal, authorized model and rebuilt set after restart."""

import json
import sys
from pathlib import Path

from adapters.wire import require, sha
from tests.migration.recovery import Witness, unavailable
from tools.learning.registry import Registry, Version
from tools.learning.selection import Authority, partition
from tools.learning.store import component


def audit(summary):
    root = summary.resolve().parent
    report = json.loads(summary.read_bytes())
    require(
        report["study"] == "signed-18/1"
        and report["synthetic"]
        and not report["release"],
        "study",
    )
    journal = Witness.attach(root / "journal", root / "heads", "signed-18")
    authority = Authority(
        *(
            json.loads((root / "provenance" / filename).read_bytes())
            for filename in ("reviews.json", "permissions.json", "origins.json")
        ),
        journal,
        root / "originals",
    )
    require(partition(authority.origins) == report["families"], "family split")
    require(len(journal.verify()) == len(authority.revoked()) == 1, "journal")
    (grant,) = authority.revoked()
    require(sha(authority.permissions[grant]["scope"]) == grant, "grant scope")
    withdrawn = report["withdrawal"]
    folders = {
        row["dataset"]: root
        / "datasets"
        / "general"
        / "tesseract-numbers"
        / component(row["dataset"])
        for row in [*report["datasets"], withdrawn]
    }
    registry = Registry(root / "models", authority, folders)
    versions = {
        key: Version("tesseract", "rus-general" if key == "best" else "numbers", digest)
        for key, digest in report["versions"].items()
    }
    affected = registry.impacted(grant, versions)
    require(
        affected == withdrawn["blocked"] == ["candidate-1", "candidate-2"],
        "incomplete withdrawal",
    )
    for tag in affected:
        unavailable(
            "expired or revoked", lambda tag=tag: registry.resolve(versions[tag])
        )
    _, files = registry.resolve(versions["best"])
    require(sha(files["reader.traineddata"].read_bytes()) == report["parent"], "parent")
    remaining = authority.open(folders[withdrawn["dataset"]])["rows"]
    require(
        len(remaining) == withdrawn["rows"] == len(authority.records) - 1
        and all(r["grant"] != grant and r["split"] == "train" for r in remaining),
        "selection",
    )
    return len(remaining)


if __name__ == "__main__":
    print("PASS", audit(Path(sys.argv[1])))
