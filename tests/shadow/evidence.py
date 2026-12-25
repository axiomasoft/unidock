"""Synthetic host inventory and independent, offline checks for trial 15."""

import json
from pathlib import Path

from adapters.wire import require, sha
from tests.fixtures.ooxml import workbook

ROOT = Path(__file__).resolve().parents[2]
BASE = ("left", "right")
VALUES = {"left": "600", "right": "600", "delta": "701"}
CONSUMERS = ("alpha", "beta")


def book(key):
    return workbook([f'<row r="1"><c r="A1"><v>{VALUES[key]}</v></c></row>'])


def inventory():
    rows = {}
    for key in (*BASE, "missing", "delta"):
        new = key == "delta"
        missing = key == "missing"
        version = "b" if new else "a"
        chain = [
            {"kind": "bundle", "id": name, "version": version, "inventory": listing, "ordinal": 0}
            for name, listing in ((key, "outer"), ("inner-" + key, "members"))
        ]
        external = {
            "kind": "document",
            "object_key": "extra" if new else "grid",
            "version_key": "2" if missing else "1",
            "occurrence": key,
        }
        data = None if missing else book(key)
        row = {
            "batch": "synthetic",
            "cut": 2 if new else 1,
            "category": "xlsx",
            "owner": "fixture",
            "external": external,
            "version_no": 2 if missing else 1,
            "origin": chain,
            "acl": "acl",
            "policy_watermark": 2 if new else 1,
            "legacy_ref": key + "/Grid/A1",
            "lifecycle": "missing" if missing else "held",
            "hold": "keep",
            "retain_until": None,
            "reason": "version_unavailable" if missing else None,
            "sha": None if missing else sha(data),
            "bytes": None if missing else len(data),
        }
        rows[key] = row
    return rows


def command(key):
    row = inventory()[key]
    require(row["lifecycle"] == "held", "version unavailable")
    return dict(
        v=1,
        delivery_key=key,
        **{k: row[k] for k in ("external", "version_no", "origin", "acl", "sha", "bytes")},
    )


def request(key):
    return sha(["host-ingest/1", "host", command(key)])


def verify_rows(rows, keys):
    require(set(rows) == set(keys), "coverage")
    for key, row in rows.items():
        addr = row["address"]
        require(
            row["request_sha"] == request(key) and row["input_sha"] == sha(inventory()[key]),
            "receipt binding",
        )
        require(
            row["value"] == VALUES[key]
            and row["part"] == "stored"
            and row["inventory"] == "complete"
            and row["expected"] == 1,
            "value or gap",
        )
        require(
            addr
            == {
                "v": 1,
                "space": row["space"],
                "rev": row["rev"],
                "snap": row["snap"],
                "part": "sheet1",
                "ref": "row1",
                "selector": {"cell": "A1"},
            },
            "wrong address",
        )
        require(
            row["receipt_sha"]
            == sha(
                {
                    "state": "accepted",
                    "rev": row["rev"],
                    "doc": row["doc"],
                    "request_sha": request(key),
                    "replica_alive": True,
                }
            ),
            "receipt",
        )
    for field in ("doc", "rev", "snap"):
        require(len({r[field] for r in rows.values()}) == len(rows), "merged " + field)
    for field in ("space", "reader"):
        require(len({r[field] for r in rows.values()}) == 1, field)
    require(rows["left"]["observation"] == rows["right"]["observation"], "different paths")


def verify(report, expected_images=None):
    if expected_images is None:
        expected_images = json.loads((ROOT / "benchmarks/baseline/regression.json").read_bytes())["images"]
    require(
        report["protocol"] == "shadow/15" and report["images"] == expected_images,
        "control",
    )
    require(report["inventory"] == inventory(), "host inventory")
    a, b = report["imports"]
    for run in (a, b):
        verify_rows(run["rows"], BASE)
        require(
            run["missing"] == {"missing": "version_unavailable"}
            and run["replays"] == 2
            and run["lost"] == "lookup"
            and run["acquisitions"] == 2,
            "import",
        )
    for k in BASE:
        one, two = a["rows"][k], b["rows"][k]
        require(
            one["space"] != two["space"]
            and one["observation"] == two["observation"]
            and one["reader"] == two["reader"],
            "two installations",
        )
    rows = dict(a["rows"], delta=report["delta"])
    verify_rows(rows, VALUES)
    require(
        report["restored"] == a["rows"] and report["returned"] == {k: rows[k] for k in ("right", "delta")},
        "return",
    )
    require(
        report["denied"] == ["status", "send", "page", "address"]
        and report["blocked"]
        == [
            "old_cut",
            "mixed_originals",
            "mixed_manifest",
            "missing_witness",
            "short_witness",
            "missing_authority",
            "lag",
        ],
        "fail closed",
    )
    steps = report["cuts"]
    require(
        [r["writer"] for r in steps] == [1, 2, 3]
        and [r["epoch"] for r in steps] == [1, 2, 3]
        and 0 < steps[0]["position"] < steps[1]["position"] < steps[2]["position"],
        "epochs or delta",
    )
    for step, n in zip(steps, (2, 3, 4), strict=True):
        require(
            step["effects"] == {c: n for c in CONSUMERS}
            and step["acks"] == 2 * n
            and step["calls"] == step["charges"] == step["confirmations"] == 0,
            "delivery or charge",
        )
    require(
        report["retry"] == {"lost": 1, "pending": 1, "duplicate_effects": 0, "repeated_ack": True}
        and len(set(report["projects"])) == len(report["projects"]) == 4,
        "retry or project",
    )
    require(
        all(r["bytes"] > 0 and r["elapsed_ms"] > 0 for r in report["copies"])
        and len(report["copies"]) == 2,
        "copies",
    )
    verify_witness(report, rows)
    protocol = json.loads((ROOT / "schemas/eval/protocol.json").read_bytes())
    require(
        report["d15"] == {"missing": protocol["strata"], "labels": 0, "arbitrations": 0}
        and report["release"] is False
        and report["false_confirmations"] == 0,
        "release",
    )


def verify_witness(report, rows):
    source, other, forward, back = report["projects"]
    require([other, forward, back] == [source + s for s in ("compare", "next", "back")], "installations")
    history = report["witness"]
    require(len(history) == 4, "journal length")
    space = rows["left"]["space"]
    prev = "0" * 64
    for i, (name, generation, kind) in enumerate(
        ((source, 1, "freeze"), (forward, 2, "writer"), (forward, 2, "freeze"), (back, 3, "writer"))
    ):
        entry = history[i]
        copy = report["copies"][i // 2]
        cut = dict(report["cuts"][i // 2])
        cut.pop("writer")
        if kind == "freeze":
            manifest = copy["manifest"]
            require(
                manifest["source"] == name
                and manifest["images"] == report["images"]
                and set(manifest["sums"]) == {"journal", "data", "originals", "authority"},
                "backup components",
            )
            payload = {
                "scope": space,
                "manifest": manifest,
                "cut": cut,
                "rows": rows if i else {k: rows[k] for k in BASE},
            }
        else:
            opened = copy["opening"]
            require(
                copy["ban"] == ("host/bundle/missing/a" if i == 1 else "host/bundle/left/a")
                and copy["offline_reads"] == generation
                and copy["second_writer"] == "writer",
                "fence",
            )
            require(
                opened["epoch"] == generation
                and opened["position"] > cut["position"]
                and opened["originals"] == cut["originals"]
                and opened["confirmations"] == opened["calls"] == opened["charges"] == 0,
                "opening state",
            )
            if i == 1:
                require(
                    opened["position"] < report["cuts"][1]["position"]
                    and all(opened[k] == cut[k] for k in ("effects", "acks", "delivery_sha")),
                    "first cut",
                )
            else:
                require(dict(opened, writer=3) == report["cuts"][2], "return cut")
            payload = {"scope": space, "cut": opened, "ban": copy["ban"]}
        require(
            entry
            == {
                "v": 1,
                "seq": i + 1,
                "key": name,
                "space": space,
                "epoch": generation,
                "writer_generation": generation,
                "kind": kind,
                "prev_sha": prev,
                "semantic_sha": sha(space),
                "watermark": f"w{generation}",
                "ts_utc": entry["ts_utc"],
                "payload_sha": sha(payload),
                "proof": sha([name, payload]),
            },
            "witness",
        )
        prev = sha(entry)
