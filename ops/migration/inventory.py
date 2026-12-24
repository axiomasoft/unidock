"""Private G13 inventory from the authenticated regression cut, no evaluator data in readers."""

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

from adapters.wire import encode, require, sha

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from corpus_report import load

import corpus


def reconcile(left, right, destination):
    before, after = load(left), load(right)
    for k in ("inventory", "tools", "protocol", "images"):
        require(before[k] == after[k], k)
    require(before["project"] != after["project"], "independent installations required")
    source, files = corpus.scan(corpus.ARCHIVE, True)
    origin = None
    if corpus.SOURCE.is_dir():
        origin = subprocess.check_output(
            ["git", "-C", corpus.SOURCE, "rev-parse", "HEAD"], text=True
        ).strip()
        require(corpus.scan(corpus.SOURCE) == (source, files), "checkout drift")
    inputs = corpus.prepare()
    rows = []
    for a, b, meta in zip(
        before["rows"], after["rows"], corpus.documents(source), strict=True
    ):
        content = (inputs / meta["file"]).read_bytes()
        require(
            len(content) == meta["bytes"] and sha(content) == meta["sha"], "original"
        )
        links = []
        for item, run in ((a, before), (b, after)):
            require(
                item["code"] == meta["code"]
                and item["sha"] == meta["sha"]
                and item["bytes"] == meta["bytes"],
                "identity",
            )
            receipt, snap = item.get("receipt"), item["snapshot"]
            if receipt:
                require(
                    snap["state"] == "sealed" and item["result"] == "accepted", "state"
                )
                require(
                    receipt["rev"] == snap["rev"]
                    and snap["id"] == meta["sha"]
                    and receipt["replica_alive"],
                    "binding",
                )
                links.append(
                    {
                        "space": run["passes"][0]["metrics"]["space"],
                        "receipt": receipt,
                        "snapshot": snap,
                    }
                )
        require(a["result"] == b["result"] and len(links) in (0, 2), "outcome")
        require(bool(links) == (a["result"] == "accepted"), "missing receipt")
        require(
            {k: v for k, v in a["stats"].items() if not k.startswith("sender_")}
            == {k: v for k, v in b["stats"].items() if not k.startswith("sender_")},
            "statistics",
        )
        if links:
            require(
                {k: v for k, v in a["snapshot"].items() if k not in ("snap", "rev")}
                == {k: v for k, v in b["snapshot"].items() if k not in ("snap", "rev")},
                "snapshot",
            )
            require(
                a["receipt"]["request_sha"] == b["receipt"]["request_sha"], "request"
            )
        require(
            a.get("field_issues") == b.get("field_issues")
            and a.get("archive") == b.get("archive"),
            "fields",
        )
        rows.append(
            dict(
                meta,
                owner="Agelto",
                cut=corpus.VERSION,
                version=source["origin"],
                occurrence="direct",
                delivery_key=meta["sha"],
                links=links,
                archive=a.get("archive"),
                result=a["result"],
                hold="keep",
                policy="local-regression",
                train=False,
                external=False,
            )
        )
    extras = json.loads((corpus.ARCHIVE / "extras.json").read_bytes())
    for sample in extras["samples"]:
        raw = (inputs / "samples" / sample["path"]).read_bytes()
        require(len(raw) == sample["bytes"] and sha(raw) == sample["sha"], "sample")
        rows.append(
            dict(
                sample,
                owner="Agelto",
                version=source["origin"],
                result="conversion_only",
                hold="keep",
                policy="local-regression",
                train=False,
                external=False,
            )
        )
    excluded = {
        "restricted_rar": {
            "archives": 3,
            "known_books": 32,
            "inventory_only": 18,
            "permission": False,
        },
        "working_catalog": {
            "count": None,
            "versions": None,
            "reason": "no authorized cut",
        },
        "historical_unreceipted": {
            "count": None,
            "reason": "unknown version/ownership",
        },
    }
    manifest = {
        "v": 1,
        "items": rows,
        "excluded": excluded,
        "files": {k: sha(v) for k, v in files.items()},
    }
    passes = []
    for run, path in ((before, left), (after, right)):
        first, second = run["passes"]
        require(
            first["content"] == second["content"] == before["passes"][0]["content"],
            "changed observations",
        )
        passes.append(
            {
                "project": run["project"],
                "report_sha": sha(path.read_bytes()),
                "metrics": [
                    {
                        k: v
                        for k, v in p.items()
                        if k not in ("sender_seconds", "metrics")
                    }
                    for p in (first, second)
                ],
                "documents_s": round(71 / first["seconds"], 3),
                "totals": run["totals"]["all"],
            }
        )
    if destination.exists():
        require(
            destination.read_bytes() == encode(manifest), "different private inventory"
        )
    else:
        with destination.open("xb") as f:
            f.write(encode(manifest))
    return {
        "annual_projection_same_mix": {
            "mean_inputs_day": round(2000000 / 365, 1),
            "mean_inputs_s": round(2000000 / (365 * 86400), 5),
            "block_bytes": round(2000000 * first["block_bytes"] / 71),
            "held_bytes": round(2000000 * first["original_bytes"] / 71),
            "raw_bytes": round(2000000 * before["totals"]["all"]["raw_bytes"] / 71),
            "wal_bytes": round(2000000 * first["wal_bytes"] / 71),
        },
        "cut": corpus.VERSION,
        "checkout": origin,
        "manifest_sha": sha(manifest),
        "verified_files": len(files),
        "results": Counter(r["result"] for r in rows),
        "unique_sha": len({r["sha"] for r in rows}),
        "missing_in_pinned_cut": 0,
        "excluded": excluded,
        "imports": passes,
    }


if __name__ == "__main__":
    import os

    os.umask(0o077)
    left, right = map(Path, sys.argv[1:])
    private = corpus.RUNS / f"migration-{left.stem}-{right.stem}.json"
    print(json.dumps(reconcile(left, right, private), indent=2))
