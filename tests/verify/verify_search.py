"""Reconcile a synthetic E07 run independently of the Rust index and PG."""

import csv
import hashlib
import re
import sys
import uuid
from pathlib import Path

from benchmarks.corpus import check


def reconcile(directory):
    inventory = directory / "inventory.csv"
    protocol = (directory / "protocol.txt").read_text()
    with inventory.open() as stream:
        rows = list(csv.DictReader(stream))
    check(len(rows) == 1204, "cardinality")
    snapshots = [(row["rev"], row["snap"]) for row in rows if not row["part"]]
    check(len(snapshots) == 2 and len({uuid.UUID(x) for pair in snapshots for x in pair}) == 4, "revision inventory")
    # Oracle from the input specification, without consulting the index.
    expected = []
    for group, (rev, snap) in enumerate(snapshots):
        expected.append((rev, snap, "", "complete", "", "", "", ""))
        for i in range(group * 600 + 1, group * 600 + 601):
            expected.append((rev, snap, f"p{i}", "stored", "", "2", "1", f"p{i}-row1"))
        if group == 0:
            expected.extend(
                [
                    (rev, snap, "blank", "empty", "verified_empty", "0", "0", ""),
                    (rev, snap, "visual", "gap", "not_reviewed", "0", "0", ""),
                ]
            )
    seen = set()
    for pos, (row, want) in enumerate(zip(rows, expected, strict=True), 1):
        check(int(row["pos"]) == pos, "position")
        check(
            tuple(row[k] for k in ("rev", "snap", "part", "state", "reason", "blocks", "matches", "first_ref")) == want,
            f"item {pos}",
        )
        proof = row["proof"]
        check(re.fullmatch("[0-9a-f]{64}", proof) and proof not in seen, "proof")
        seen.add(proof)
    for marker in (
        "restart=83 pending=1179 prepared=37 unique=1200 revoked=600",
        "opens_delta=0 sends_delta=0",
        "stale=version building=true missing=1",
        "formula_changed=true invalid_output=closed",
        "forged_transform=denied",
        "excess=denied",
        "missing_transform=denied",
        "revoked_transform=denied",
        "context_revoked=true candidates_confirmed=0",
        "long_utf8=3000",
        "published_insert=denied authority_down=closed",
        "matched=1",
        "expiry=Stale guard=closed",
        "test result: ok. 7 passed; 0 failed",
        rows[-1]["snap"],
    ):
        check(marker in protocol, marker)
    print(
        "E07 matched 2 snapshots, 1200 stored, 1 empty, 1 gap, last p1200",
        hashlib.sha256(inventory.read_bytes()).hexdigest(),
    )


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python3 -B -m tests.verify.verify_search <output-dir>")
    reconcile(Path(sys.argv[1]))
