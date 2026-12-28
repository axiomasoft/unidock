"""Re-read stage 17 observations by exact address using a fresh D18 client."""

import argparse
import json
from pathlib import Path

from adapters.host.client import LOCAL, read
from benchmarks.corpus import check
from tests.verify.verify_batch import rows
from tests.verify.verify_batch_points import verify


def extended(folder, project):
    verify(folder, project)
    points = {
        "EST-GSFX-LSR-001": ("part2",),
        "EST-GSFX-LSR-002": ("part2",),
        "EST-XLSX-SSR-001": ("member5", "member10"),
        "EST-XLS-LSR-001": ("sheet1",),
        "EST-XLS-SSR-002": ("sheet1",),
        "EST-DOC-LSR-001": ("sheet1",),
    }
    seen = set()
    for row in rows(folder):
        code = row["code"]
        if code not in points:
            continue
        pending = set(points[code])
        with (folder / row["details"]).open("rb") as stream:
            for line in stream:
                for item in json.loads(line)["items"]:
                    part = item["address"]["part"]
                    if part not in pending or (row["format"] == "xls" and not item["value"].get("local_refs")):
                        continue
                    response = read(LOCAL, row["receipt"], {"address": item["address"]}, project=project)
                    check(response["item"] == item, "point mismatch")
                    pending.remove(part)
                    seen.add((code, part))
                if not pending:
                    break
    check(seen == {(code, p) for code, parts in points.items() for p in parts}, "missing point")
    print("PASS", project, len(seen), "record addresses")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("--project", required=True)
    args = parser.parse_args()
    extended(args.folder, args.project)
