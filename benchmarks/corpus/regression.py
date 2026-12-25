"""Fail on any change to the pinned inputs, observations or per-file scores."""
import argparse
import json
from pathlib import Path

from benchmarks.corpus import ROOT, check, encode, sha
from benchmarks.corpus.report import load


def scores(stats):
    return {k: v for k, v in stats.items() if k not in ("sender_us_1", "sender_us_2")}


def evidence(report):
    first, replay = report["passes"]
    check(first["content"] == replay["content"], "different replay observations")
    rows = [[r["code"], r["format"], r["sha"], r["result"], scores(r["stats"])]
            for r in report["rows"]]
    result = {
        "protocol": report["protocol"],
        "inventory_sha256": sha(encode(report["inventory"])),
        "tools_sha256": sha(encode(report["tools"])),
        "observations_sha256": first["content"],
        "per_file_sha256": sha(encode(rows)),
        "totals": {fmt: scores(stats) for fmt, stats in report["totals"].items()
                   if fmt in ("all", "xls", "xlsx")},
    }
    if report["protocol"] in ("native-regression/2", "native-regression/3", "native-regression/4"):
        result["biff_sha256"] = sha(encode(report["biff"]))
    if report["protocol"] == "native-regression/4":
        result["runtime"] = report["runtime"]
    return result


def verify(path, expected):
    report = load(path)
    result = evidence(report)
    check(result.keys() == expected.keys(), "regression evidence keys")
    for key, value in expected.items():
        check(result.get(key) == value, f"regression mismatch: {key}")
    print("PASS", path.name, "observations", result["observations_sha256"],
          "inputs", result["totals"]["all"]["inputs"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path, nargs="+")
    parser.add_argument(
        "--baseline",
        type=Path,
        default=ROOT / "benchmarks/baseline/regression.json",
        help="Path to the reference baseline JSON (default: benchmarks/baseline/regression.json)",
    )
    args = parser.parse_args()
    baseline = json.loads(args.baseline.read_bytes())["regression"]
    for path in args.reports:
        verify(path, baseline)
