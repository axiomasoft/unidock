"""Verify the published synthetic transcript, or check a fresh run before publication."""

import argparse
import json
import sys
from pathlib import Path

from corpus import ROOT, check, sha

sys.path.insert(0, str(ROOT))
from ops.shadow.evidence import verify

OUT = ROOT / "reports/15"


def regression():
    reference = json.loads((OUT.parent / "14/regression.json").read_bytes())[-1]
    before, after = json.loads((OUT / "regression.json").read_bytes())
    check(len({r["report_sha256"] for r in (reference, before, after)}) == 3, "same report")
    for run in (before, after):
        check(
            all(
                run[key] == value
                for key, value in reference.items()
                if key not in ("report_sha256", "passes")
            ),
            "regression",
        )
        check(len(run["passes"]) == 2, "replay")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summarize", type=Path)
    args = parser.parse_args()
    if args.summarize:
        data = args.summarize.read_bytes()
        report = json.loads(data)
        verify(report)
        print(json.dumps(dict(report, report_sha256=sha(data)), indent=2))
    else:
        report = json.loads((OUT / "shadow.json").read_bytes())
        digest = report.pop("report_sha256")
        check(sha((json.dumps(report, indent=2) + "\n").encode()) == digest, "transcript")
        verify(report)
        regression()
        print("PASS shadow/15, two imports, three epochs, two recipients, regression")
