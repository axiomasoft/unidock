"""Verify stage 12 public counters, optionally rederive regression evidence."""

import argparse
import json
import re
import sys
from contextlib import redirect_stdout
from pathlib import Path

from benchmarks.corpus import ROOT, check, sha
from benchmarks.corpus.regression import evidence, verify
from benchmarks.corpus.report import load

OUT = ROOT / "target/reports/capacity"
BASELINE = ROOT / "benchmarks/baseline/regression.json"


def regression(path, images, baseline_path=BASELINE):
    baseline = json.loads(Path(baseline_path).read_bytes())["regression"]
    with redirect_stdout(sys.stderr):
        verify(path, baseline)
    run = load(path)
    check(run["images"] == images, "unexpected images")
    first, repeat = run["passes"]
    check(first["fingerprint"] == repeat["fingerprint"], "replay")
    keys = ("fields", "correct", "wrong", "missing")
    books = run["biff"]["books"].values()
    hashes = {k: v for k, v in evidence(run).items() if k.endswith("_sha256")}
    return dict(
        report_sha256=sha(path.read_bytes()),
        **hashes,
        xlsx={key: run["totals"]["xlsx"][key] for key in keys},
        biff={key: sum(book["counts"][key] for book in books) for key in (*keys, "blank")},
        stable_replay=True,
        inputs=len(run["rows"]),
        false_confirmations=run["totals"]["all"]["false_confirmations"],
        passes=[
            {
                k: p[k]
                for k in (
                    "block_bytes",
                    "original_bytes",
                    "index_bytes",
                    "wal_bytes",
                    "database_bytes",
                    "app_peak",
                    "db_peak",
                )
            }
            for p in (first, repeat)
        ],
    )


def check_layers():
    lines = (OUT / "layers.txt").read_text().splitlines()
    runs = {}
    counts = dict(xlsx=120000, pdf=32000, ocr=20110, png=3426)
    for line in lines:
        if not line.startswith("E04 ") or " frames=" not in line:
            continue
        _, layer, mode, n, frames, packed, sizes, *_ = line.split()
        check(n == f"N={counts[layer]}" and int(packed.split("=")[1]) > 0, "input count")
        b = json.loads(sizes)
        check(b["total"] >= b["indexes"] + b["toast"] and b["wal"] > 0, "accounting")
        check((layer, mode) not in runs, "duplicate case")
        runs[layer, mode] = frames
    check(len(runs) == 19 and runs["png", "rows"] == "frames=3426", "matrix")
    for layer in ("xlsx", "pdf", "ocr"):
        for size in ("64", "256"):
            check(runs[layer, "j" + size] == runs[layer, "z" + size], "frame boundaries")
    check(
        any(line.startswith("objects png N=3426 ") and line.endswith("orphan_reused=1") for line in lines),
        "object retry",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare", type=Path, nargs=2, metavar=("BEFORE", "AFTER"))
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--dir", type=Path, default=OUT)
    args = parser.parse_args()
    base = json.loads(args.baseline.read_bytes())
    expected_images = base.get("current_images", base.get("images"))
    if args.compare:
        runs = [regression(p, expected_images, args.baseline) for p in args.compare]
        print(json.dumps(runs, indent=2))
        return
    check_layers()
    result = json.loads((args.dir / "capacity.json").read_bytes())
    check(result["images"] == expected_images and result["protocol"] == "storage/12", "build")
    runs = json.loads((args.dir / "regression.json").read_bytes())
    check(len(runs) == 2 and runs[0]["report_sha256"] != runs[1]["report_sha256"], "control")
    for run in runs:
        check(
            re.fullmatch("[0-9a-f]{64}", run["report_sha256"])
            and run["stable_replay"]
            and run["inputs"] == 71
            and run["false_confirmations"] == 0
            and all(
                run[k] == v for k, v in base["regression"].items() if k.endswith("_sha256") or k in ("xlsx", "biff")
            ),
            "regression",
        )
    check([s["history"] for s in result["steps"]] == [5000, 50000, 500000], "steps")
    for step in result["steps"]:
        check(
            set(step["us"]) == {"lookup", "first", "warm", "ready", "send", "repeat", "revoke_reconcile"},
            "missing operation",
        )
        for sample in [*step["us"].values(), step["queue"]["pick_us"]]:
            check(sample["n"] == 20 and 0 < sample["p50"] <= sample["p95"] <= sample["maximum"], "rank")
        check(len(step["first_db_rbytes"]) == 20 and min(step["first_db_rbytes"]) > 0, "device reads")
        sizes = step["fs"]
        check(sizes["total"] == sizes["indexes"] + sizes["heap_aux"] + sizes["toast_with_index"], "double count")
        check(step["hits"] == 3 and all(v > 0 for v in step["memory_peak"].values()), "probe")
    r = result["recovery"]
    check(
        r["matched"] == r["blocked_before"] == 6
        and r["denied_after"] == r["independent_after"] == 3
        and r["epoch"] == 62
        and min(r["save_ms"], r["restore_ms"]) > 0,
        "recovery",
    )
    check(sum(sum(r[k].values()) for k in ("source", "restored", "archive")) == r["peak_sample_bytes"], "peak")
    print("PASS storage/12: 19 cases, 3 steps, restore, rights, regression")


if __name__ == "__main__":
    main()
