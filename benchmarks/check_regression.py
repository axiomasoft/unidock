"""Fail on any change to the pinned inputs, observations or per-file scores."""
import argparse
import json
from pathlib import Path

from benchmarks.corpus import ROOT, check, encode, sha
from benchmarks.corpus_report import load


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
    if result["protocol"] == "native-regression/3" and expected["protocol"] == "native-regression/2":
        # Only the version and tool layout changed. Keep every other stage 10 assertion.
        pins = json.loads((ROOT / "reports/16/tools.json").read_bytes())
        old, new = pins[expected["protocol"]], pins[result["protocol"]]
        check(sha(encode(old["tools"])) == old["sha256"] == expected["tools_sha256"], "old tools")
        check(report["tools"] == new["tools"] and new["tools"].keys() == old["tools"].keys(),
              "relocated tools")
        expected = dict(expected, protocol="native-regression/3", tools_sha256=new["sha256"])
    check(result.keys() == expected.keys(), "regression evidence keys")
    for key, value in expected.items():
        check(result.get(key) == value, f"regression mismatch: {key}")
    print("PASS", path.name, "observations", result["observations_sha256"],
          "inputs", result["totals"]["all"]["inputs"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path, nargs="+")
    parser.add_argument("--stage", choices=("09", "10", "17"), default="10")
    args = parser.parse_args()
    name = {"09": "09/platform.json", "10": "10/xls.json", "17": "17/regression.json"}[args.stage]
    baseline = json.loads((ROOT / "reports" / name).read_bytes())["regression"]
    for path in args.reports:
        verify(path, baseline)
