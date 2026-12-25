"""Unit tests for Quint/TLC/ITF formal specification synchronization."""

from __future__ import annotations

import unittest

from tools.security.check_spec_sync import check_spec_sync


class SpecSyncTests(unittest.TestCase):
    def test_spec_matches_migrations_and_contains_all_properties(self) -> None:
        result = check_spec_sync()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["invariants"], 7)
        self.assertEqual(result["liveness_properties"], 2)
        self.assertEqual(result["spec_migration_version"], result["migration_count"])


if __name__ == "__main__":
    unittest.main()
