"""Re-read one exact cell per selected document with the standalone host-read client."""

import argparse
import json
from pathlib import Path

from adapters.host.client import LOCAL, read
from benchmarks.corpus import check
from tests.verify.verify_batch import rows

POINTS = {
    "MIX-XLSX-001": "F3",
    "EST-XLSX-LSR-001": "A45",
    "EST-XLSX-COM-002": "G14",
    "EST-XLSX-SSR-001": "D36",
    "EST-XLS-LSR-001": "P64",
    "EST-XLS-SSR-002": "F13",
    "EST-DOC-LSR-001": "G301",
}


def verify(folder, project):
    matched = {}
    for row in rows(folder):
        code = row["code"]
        if code not in POINTS:
            continue
        key = POINTS[code]
        with (folder / row["details"]).open("rb") as stream:
            item = next(
                i
                for line in stream
                for i in json.loads(line)["items"]
                if i["address"]["part"] == "sheet1" and key in i["value"]["cells"]
            )
        addr = dict(item["address"], selector={"cell": key})
        cell = item["value"]["cells"][key]
        actual = read(LOCAL, row["receipt"], {"address": addr}, project=project)
        check(actual["item"] == dict(address=addr, value=cell), "cell mismatch")
        if code == "MIX-XLSX-001":
            check(cell["cache"]["lexeme"] == "600" and cell["formula"]["source"] == "D3*E3", "F3")
            print(json.dumps(addr))
        matched[code] = key
    check(matched == POINTS, "missing point")
    print("PASS", project, len(matched), "cell addresses")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--project", required=True)
    args = parser.parse_args()
    verify(args.folder, args.project)
