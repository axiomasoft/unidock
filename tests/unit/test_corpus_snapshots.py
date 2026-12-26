"""Integrity, schema, coverage, size, and D15 isolation tests for corpus/snapshots/."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from tools.eval.snapshots import (
    load_archive,
    reserved_families,
    validate_family_splits,
    verify_sha256sums,
)

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOTS_DIR = ROOT / "corpus/snapshots"
INDEX_PATH = ROOT / "corpus/archive/index.json"
MAX_GZ_BYTES = 5 * 1024 * 1024


class CorpusSnapshotsTests(unittest.TestCase):
    def test_archive_integrity_coverage_and_d15_isolation(self) -> None:
        count = verify_sha256sums(SNAPSHOTS_DIR, recursive=True)
        self.assertEqual(count, 71)

        index = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
        expected = {row["code"]: row for row in index["rows"]}
        self.assertEqual(len(expected), 71)

        gz_files = sorted(SNAPSHOTS_DIR.rglob("*.snapshot.json.gz"))
        self.assertEqual(len(gz_files), 71)
        for gz in gz_files:
            self.assertLess(
                gz.stat().st_size,
                MAX_GZ_BYTES,
                f"compressed snapshot exceeds 5 MiB: {gz.relative_to(ROOT)}",
            )

        snaps = load_archive(SNAPSHOTS_DIR, recursive=True)
        self.assertEqual(len(snaps), 71)
        splits = validate_family_splits(snaps)
        self.assertEqual(splits, {"train": 0, "validation": 71, "holdout": 0})

        by_id = {s["snapshot_id"]: s for s in snaps}
        self.assertEqual(set(by_id), set(expected))
        expected_families: set[str] = set()
        for code, meta in expected.items():
            snap = by_id[code]
            self.assertEqual(snap["source_sha"], meta["sha"], code)
            self.assertEqual(snap["family_id"], meta["family"], code)
            self.assertEqual(snap["cohort"], "validation", code)
            self.assertTrue(snap["pages"], code)
            expected_families.add(meta["family"])

        self.assertEqual(reserved_families(snaps), frozenset(expected_families))


if __name__ == "__main__":
    unittest.main()
