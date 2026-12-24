"""Reopen a completed local experiment after both grants were revoked.

No import of training engines and no inference. Only identifiers and counts
leave this audit. Its trust anchors are the local publisher and current heads.
"""

import json
import sys
from collections import Counter
from pathlib import Path

from adapters.wire import require, sha
from tests.migration.recovery import Witness, unavailable
from tools.learning.registry import Registry, Version
from tools.learning.selection import Authority, partition
from tools.learning.store import verified


def audit(root):
    root = root.resolve()

    def read(name):
        return json.loads((root / name).read_bytes())

    summary = read("trial.json")
    journal = Witness.attach(root / "revoke", root / "heads", "synthetic-08")
    authority = Authority(
        read("provenance/reviews.json"),
        read("provenance/permissions.json"),
        read("provenance/origins.json"),
        journal,
        root / "originals",
    )
    cohorts = partition(authority.origins)
    require(cohorts == summary["groups"], "changed split")
    models = {k: Version(**v) for k, v in summary["registry"].items()}
    folders = {
        s["id"]: root
        / "datasets"
        / ("agelto" if name == "scale" else "general")
        / name
        / s["id"]
        for name, s in summary["sets"].items()
    }
    registry = Registry(root / "models", authority, folders)
    prior = read("prior/record.json")
    observation = sha([prior["decision"], prior["value"]])
    require(
        observation == summary["controls"]["impacted_observation"]
        and prior["decision"]["method"] == vars(models["numbers"]),
        "unlinked observation",
    )
    require(
        sha(read("observations/trace.json")) == summary["comparison"]["trace"], "trace"
    )
    frames = journal.verify()
    require(len(frames) == len(authority.revoked()) == 2, "revocations")
    denied = set()
    impact = []
    for frame in frames:
        grant = frame["key"]
        issue, purpose, processor = authority.permissions[grant]["scope"]
        require(
            grant == sha([issue, purpose, processor]) and purpose == "general", "scope"
        )
        run = summary["runs"][processor]
        run_sha = sha(run)
        verified(root / "runs" / run_sha / "run.json", run_sha)
        dataset = run["dataset"]
        meta = json.loads(
            verified(folders[dataset] / "manifest.json", dataset).read_bytes()
        )
        matching = [r for r in meta["rows"] if r["grant"] == grant]
        require(
            len(matching) == 1
            and matching[0]["issue"] == issue
            and matching[0]["split"] == "train",
            "example",
        )
        affected = registry.impacted(grant, models)
        for tag in affected:
            unavailable(
                "expired or revoked", lambda tag=tag: registry.resolve(models[tag])
            )
            raw = verified(
                models[tag].path(registry.root) / "manifest.json", models[tag].version
            ).read_bytes()
            require(json.loads(raw)["run"] == run, "model run")
        denied.update(affected)
        impact.append(
            {
                "issue": issue,
                "scope": processor,
                "dataset": dataset,
                "run": run_sha,
                "splits": Counter(r["split"] for r in meta["rows"]),
                "versions": {k: models[k].version for k in affected},
                "affected_prior": observation if "numbers" in affected else None,
            }
        )
    require(
        [sorted(r["versions"]) for r in impact]
        == summary["controls"]["revoked_dependencies"],
        "impact",
    )
    for tag in models.keys() - denied:
        registry.resolve(models[tag])
    domain = authority.open(folders[summary["sets"]["scale"]["id"]])
    update = authority.open(
        root
        / "datasets/general/tesseract-numbers"
        / summary["controls"]["after_revoke_dataset"]
    )
    require(
        len(update["rows"]) == 311 and len(domain["rows"]) == 1, "independent selection"
    )
    return {
        "impact": impact,
        "still_available": sorted(models.keys() - denied),
        "retained_subject_examples": len(domain["rows"]),
        "retained_technical_examples": len(update["rows"]),
        "blocked_after_restart": sorted(denied),
        "families": cohorts,
    }


if __name__ == "__main__":
    print(json.dumps(audit(Path(sys.argv[1])), indent=2, sort_keys=True))
