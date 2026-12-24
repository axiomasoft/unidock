"""Fail on any change to the pinned inputs, observations or per-file scores."""
import argparse
import json
from pathlib import Path

from corpus import ROOT, check, encode, sha
from corpus_report import load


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
    if report["protocol"] == "native-regression/2":
        result["biff_sha256"] = sha(encode(report["biff"]))
    return result


def verify(path, expected):
    result = evidence(load(path))
    check(result.keys() == expected.keys(), "regression evidence keys")
    for key, value in expected.items():
        check(result.get(key) == value, f"regression mismatch: {key}")
    print("PASS", path.name, "observations", result["observations_sha256"],
          "inputs", result["totals"]["all"]["inputs"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path, nargs="+")
    parser.add_argument("--stage", choices=("09", "10"), default="10")
    args = parser.parse_args()
    name = "09/platform.json" if args.stage == "09" else "10/xls.json"
    baseline = json.loads((ROOT / "reports" / name).read_bytes())["regression"]
    for path in args.reports:
        verify(path, baseline)
