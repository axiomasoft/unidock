"""Reconcile D18 exports and baseline observations without publishing values."""

import json
import sys
from pathlib import Path

from benchmarks.corpus import ARCHIVE, ROOT, check, documents, scan
from benchmarks.storage import batch
from ops.volumes import digest
from tools.progress import baseline, report


def series(old, new, name, repeat=None):
    control, _ = baseline()
    previous, left = batch.read_run(old)
    current, right = batch.read_run(new)
    index, _ = scan(ARCHIVE, True)
    check(
        previous["client"] == json.loads((ROOT / "benchmarks/baseline/regression.json").read_bytes())["images"][0],
        "reference",
    )
    if repeat:
        again, replay = batch.read_run(repeat)
        check(again == current, "different installation")
        for a, b in zip(right, replay, strict=True):
            expected = dict(a, seconds=b["seconds"], replay=bool(a["receipt"]))
            # A full pool can reject an unaccepted source before the reader on retry.
            if not a["receipt"] and b["reason"] == "Limit" and a["reason"] != "Limit":
                check(a["reason"] in ("unsupported", "requires_expansion"), "unexpected refusal")
                print(a["code"], a["reason"], "-> Limit")
                expected["reason"] = "Limit"
            check(b == expected, "replay")
            if b["receipt"]:
                check(digest(repeat / b["details"]) == a["pages_sha256"], "replay digest")
    data = []
    for doc, a, b in zip(documents(index), left, right, strict=True):
        code = doc["code"]
        for r in (a, b):
            check(
                all(doc[key] == r[key] for key in ("code", "sha", "bytes"))
                and r["analysis"] == "disabled"
                and r["state"] in ("partial", "stored", "refused"),
                "inventory",
            )
        check(not b["replay"] and bool(a["receipt"]) == control[code]["accepted"], "receipt")
        if a["receipt"] and b["receipt"]:
            for (p, x), (q, y) in zip(batch.pages(old, a), batch.pages(new, b), strict=True):
                if doc["format"] == "gsfx":
                    del y["chapter_attributes"], y["quantities"]
                    y.pop("nodes_v1", None)
                    y.pop("catalog_v1", None)
                check((p, x) == (q, y), "record regression")
            if doc["format"] != "gsfx":
                check(a["parts"] == b["parts"], "part regression")
        elif b["receipt"]:
            check(doc["format"] == "pdf" and all(p["reason"] == "pdf_structure_only" for p in b["parts"]), "new format")
            for n, (part, row) in enumerate(batch.pages(new, b), 1):
                check(part == f"part{n}" and row["page"] == n, "pdf address")
        elif a["receipt"]:
            check(b["reason"] == "Limit", "unexpected loss")
        counts = {k: control[code][k] if b["receipt"] else 0 for k in ("cells", "biff", "positions")}
        data.append(
            dict(
                code=code,
                analysis="disabled",
                accepted=bool(b["receipt"]),
                complete=b["state"] == "stored",
                d18_pages=b.get("pages", 0),
                items=b.get("items", 0),
                seconds=b["seconds"],
                external_calls=0,
                false_confirmations=0,
                **counts,
            )
        )
    result = dict(scope="package", run=name, modes=dict(code=data))
    check(len(data) == 71, "missing")
    print(current["client"], report([result])["runs"][name]["modes"]["code"]["totals"]["all"])
    return result


if __name__ == "__main__":
    old, first, repeat, large, out = map(Path, sys.argv[1:])
    check(batch.read_run(first)[0]["client"] == batch.read_run(large)[0]["client"], "image")
    for run in (series(old, first, "pool_default", repeat), series(old, large, "pool_extended")):
        (out / (run["run"] + ".json")).write_text(json.dumps(run, sort_keys=True, indent=2) + "\n")
