"""Publish only aggregate counts, technical gaps and fingerprints of an XLS trial."""

import argparse
import json
from pathlib import Path

from benchmarks.corpus import ROOT, check, sha
from benchmarks.corpus.regression import evidence, scores
from benchmarks.corpus.report import load


def summary(control, current, baseline_path=ROOT / "benchmarks/baseline/regression.json"):
    old, new = load(control), load(current)
    baseline = json.loads(Path(baseline_path).read_bytes())
    prior = baseline["regression"]
    before, after = evidence(old), evidence(new)
    expected_images = (
        baseline["images"] if "images" in baseline else [baseline["current"][k] for k in ("application", "database")]
    )
    check(old["images"] == expected_images, "unexpected control images")
    for key in ("inventory_sha256", "observations_sha256"):
        check(before[key] == prior[key], "baseline " + key)
    for key in ("protocol", "inventory_sha256", "tools_sha256"):
        check(before[key] == after[key], f"different {key}")
    check(old["independent"] == new["independent"], "XLSX physical inventory")
    for key in ("olefile", "other_blocks_sha256", "other_locations_sha256"):
        check(old["biff"][key] == new["biff"][key], f"different {key}")
    check(old["biff"]["books"].keys() == new["biff"]["books"].keys(), "BIFF inputs")
    books = []
    for a, b in zip(old["rows"], new["rows"], strict=True):
        key = a["sha"]
        check(all(a[k] == b[k] for k in ("sha", "code", "format", "result")), "input changed")
        if key not in old["biff"]["books"]:
            check(scores(a["stats"]) == scores(b["stats"]), "other score changed")
            continue
        left, right = (r["biff"]["books"][key] for r in (old, new))
        check(left["labels_sha256"] == right["labels_sha256"], "BIFF labels")
        count = right["counts"]
        check(
            count["correct"] == count["fields"]
            and not count["wrong"]
            and not count["missing"]
            and count["fields"] == count["blank"] + count["nonblank_correct"],
            "BIFF mismatch",
        )
        books.append(
            dict(
                code=b["code"],
                format=b["format"],
                labels_sha256=right["labels_sha256"],
                before={k: left["counts"][k] for k in ("correct", "wrong", "missing")},
                current=count,
                parts=b["snapshot"]["parts"],
            )
        )
    check(len(books) == 8 and after["totals"]["xls"]["parts"] == 9, "BIFF coverage")
    all_ = after["totals"]["all"]
    xlsx = after["totals"]["xlsx"]
    check(
        xlsx["fields"] == xlsx["correct"] == 796
        and all_["estimate_missing"] == 5647
        and all_["confirmations"] == all_["false_confirmations"] == all_["usd8"] == 0,
        "XLSX, application fields or confirmations",
    )
    columns = (
        "inputs",
        "parts",
        "read",
        "empty",
        "gaps",
        "unknown",
        "fields",
        "correct",
        "wrong",
        "missing",
        "false_confirmations",
        "estimate_fields",
        "estimate_missing",
    )
    formats = {fmt: {k: totals.get(k, 0) for k in columns} for fmt, totals in new["totals"].items() if fmt != "all"}
    blocks = {name: report["passes"][0]["block_bytes"] for name, report in (("control", old), ("current", new))}
    return dict(
        block_relation_bytes=blocks,
        control_sha256=sha(control.read_bytes()),
        current_sha256=sha(current.read_bytes()),
        current_images=new["images"],
        control_observations=before["observations_sha256"],
        olefile=new["biff"]["olefile"],
        other_blocks_sha256=new["biff"]["other_blocks_sha256"],
        other_locations_sha256=new["biff"]["other_locations_sha256"],
        books=books,
        formats=formats,
        regression=after,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("control", type=Path)
    parser.add_argument("current", type=Path)
    parser.add_argument("--baseline", type=Path, default=ROOT / "benchmarks/baseline/regression.json")
    args = parser.parse_args()
    print(json.dumps(summary(args.control, args.current, args.baseline), indent=2))
