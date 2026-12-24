"""Compare logical training results separately from archive metadata and run IDs."""

import json
import sys
from pathlib import Path

from adapters.wire import require, sha


def compare(left, right):
    a, b = [json.loads(path.read_bytes()) for path in (left, right)]
    require(left.resolve().parent != right.resolve().parent, "same trial")
    key = "sets" if "sets" in a else "datasets"
    require(
        a[key] == b[key] and a["runs"].keys() == b["runs"].keys(),
        "different selection",
    )
    comparisons = {}
    for engine, run in a["runs"].items():
        other = b["runs"][engine]
        require(
            all(
                run[k] == other[k]
                for k in (
                    "processor",
                    "dataset",
                    "seed",
                    "source",
                    "parameters",
                    "requirements",
                )
            ),
            "different recipe",
        )
        require(
            run.get("start_sha") == other.get("start_sha") and sha(run) != sha(other),
            "invalid replay",
        )
        comparisons[engine] = {
            "first_run": sha(run),
            "second_run": sha(other),
            "same_artifact": {
                key: digest == other["artifacts"][key]
                for key, digest in run["artifacts"].items()
            },
            "same_final_parameters": run["weights"][1] == other["weights"][1]
            if engine == "keras-comma"
            else run["artifacts"]["numbers-out.lstm"]
            == other["artifacts"]["numbers-out.lstm"],
        }
    if key == "sets":
        require(a["frozen"] == b["frozen"], "different evaluation")
        first, second = a["comparison"], b["comparison"]
        comparisons["evaluation"] = {
            "primary": sha(a),
            "repeat": sha(b),
            "same": {
                k: first[k] == second[k]
                for k in (
                    "study",
                    "trace",
                    "lexemes",
                    "comma",
                    "locations",
                    "disagree",
                    "confirmed",
                )
            },
            "repeat_resources": second["resources"],
        }
    return comparisons


if __name__ == "__main__":
    print(json.dumps(compare(*map(Path, sys.argv[1:])), indent=2))
