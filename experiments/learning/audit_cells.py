"""Reopen the cells trial with no inference and no access to revoked weights."""

import json
import sys
from pathlib import Path

from adapters.wire import require, sha
from tests.migration.recovery import Witness, unavailable
from tools.learning.registry import Registry, Version
from tools.learning.selection import Authority, partition
from tools.learning.store import component, verified

from .cells import STUDY, components, evaluate, tile
from .synthetic import PROCESSORS, png


def audit(summary):
    root = summary.resolve().parent
    report = json.loads(summary.read_bytes())
    require(
        report["study"] in (STUDY, "cells-18/1")
        and report["synthetic"]
        and not report["release"],
        "study",
    )

    def read(name):
        return json.loads((root / "provenance" / (name + ".json")).read_bytes())

    trace = read("trace")
    require(sha(trace) == report["trace"], "trace")
    journal = Witness.attach(root / "journal", root / "heads", "signed-18")
    authority = Authority(
        read("reviews"),
        read("permissions"),
        read("origins"),
        journal,
        root / "originals",
    )
    if report["study"] == STUDY:
        require(
            all(
                row["target"]["population"] == report["population"]
                for row in authority.records.values()
            ),
            "mixed populations",
        )
    require(partition(authority.origins) == report["families"], "family split")
    require(len(journal.verify()) == len(authority.revoked()) == 2, "journal")
    models = {k: Version(**v) for k, v in report["versions"].items()}
    withdrawal = report["withdrawal"]
    folders = {
        entry["id"]: root
        / "datasets"
        / "general"
        / component(processor)
        / component(entry["id"])
        for sets in [report["sets"], withdrawal["remaining"]]
        for processor, entry in sets.items()
    }
    registry = Registry(root / "models", authority, folders)
    expected = {
        "tesseract-numbers": ["integer", "numbers"],
        "keras-comma": ["keras", "litert"],
    }
    require(withdrawal["blocked"] == expected, "missing dependent models")
    issues, processors = set(), set()
    for frame in journal.verify():
        grant = frame["key"]
        permission = authority.permissions[grant]
        issue, purpose, processor = permission["scope"]
        require(
            grant == sha(permission["scope"])
            and sha(permission) == frame["payload_sha"]
            and purpose == "general",
            "grant",
        )
        issues.add(issue)
        processors.add(processor)
        blocked = registry.impacted(grant, models)
        require(blocked == expected[processor], "dependencies")
        for tag in blocked:
            unavailable(
                "expired or revoked", lambda tag=tag: registry.resolve(models[tag])
            )
        data = authority.open(folders[withdrawal["remaining"][processor]["id"]])
        remain = {row["issue"] for row in data["rows"]}
        require(
            len(remain) == 191 and remain == set(authority.records) - {issue},
            "selection",
        )
        require(data["processor"] == processor and data["purpose"] == purpose, "scope")
    require(len(issues) == 1 and processors == set(PROCESSORS), "unrelated withdrawals")
    _, files = registry.resolve(models["best"])
    require(
        sha(files["reader.traineddata"].read_bytes())
        == report["runs"][PROCESSORS[0]]["start_sha"],
        "base",
    )
    probes = read("probes")
    for group, rows in probes.items():
        labels = {row["address"]["crop_sha"]: row["truth"] for row in rows}
        require(sha(labels) == report["results"][group]["probe"], "probe")
        for row in rows:
            addr = row["address"]
            origin = authority.origins[addr["original"]]
            require(
                origin["address"] == sha(addr) and origin["split"] == "probe",
                "reserved",
            )
            if group == "cells":
                cell = verified(
                    root / "cells" / component(addr["cell"]) / "page.png", addr["cell"]
                )
                strip = tile(cell.read_bytes(), addr["turn_cw"], addr["line"])
                require(
                    sha(png(strip)) == addr["original"]
                    and sha(png(strip.crop(addr["polygon"]))) == addr["crop_sha"],
                    "pixels",
                )
        baseline = trace["readings"]["best"]
        scores = {
            m: evaluate(rows, values, baseline)
            for m, values in trace["readings"].items()
        }
        require(report["results"][group]["readings"] == scores, "score")
        if report["study"] == STUDY:
            parts = {
                m: components(rows, values) for m, values in trace["readings"].items()
            }
            require(report["results"][group]["components"] == parts, "parts")
    return withdrawal["blocked"]


if __name__ == "__main__":
    print("PASS", audit(Path(sys.argv[1])))
