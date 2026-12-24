"""Public counts only. Print one CSV or compare two compatible private reports."""
import argparse
import csv
import json
from pathlib import Path
import sys

from benchmarks.corpus import VERSION, check


def load(path):
    report = json.loads(path.read_bytes())
    check(report["inventory"]["version"] == VERSION, "different corpus")
    check(len(report["rows"]) == 71 and len(report["passes"]) == 2, "incomplete run")
    check(report["passes"][0]["fingerprint"] == report["passes"][1]["fingerprint"], "replay")
    return report


def export(report):
    writer = csv.writer(sys.stdout, lineterminator="\n")
    columns = ("verified", "accepted", "sealed", "read", "parts", "gaps", "unknown",
               "correct", "fields", "wrong", "missing", "estimate_fields", "estimate_missing",
               "confirmations", "false_confirmations", "usd8", "raw_bytes", "gzip_bytes",
               "original_bytes", "sender_us_1", "sender_us_2")
    writer.writerow(["code", "format", "result", "reason", *columns])
    for row in report["rows"]:
        snap = row["snapshot"]
        reason = ""
        if snap:
            reason = snap["reason"] or ",".join(p[2] for p in snap["parts"] if p[2])
        writer.writerow([row["code"], row["format"], row["result"], reason,
                         *(row["stats"][k] for k in columns)])


def compare(a, b):
    for k in ("inventory", "protocol", "tools"):
        check(a[k] == b[k], f"different {k}")
    check([r["sha"] for r in a["rows"]] == [r["sha"] for r in b["rows"]], "different inputs")
    print("projects", a["project"], b["project"])
    print("same observations", a["passes"][0]["content"] == b["passes"][0]["content"])
    for fmt, values in a["totals"].items():
        other = b["totals"][fmt]
        print(fmt, {k: (values.get(k), other.get(k)) for k in sorted(values.keys() | other.keys())
                    if values.get(k) != other.get(k)})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("first", type=Path)
    parser.add_argument("second", type=Path, nargs="?")
    args = parser.parse_args()
    first = load(args.first)
    if args.second:
        compare(first, load(args.second))
    else:
        export(first)
