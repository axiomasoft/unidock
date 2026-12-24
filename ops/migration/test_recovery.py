"""Small offline negative controls, separate from the load run."""

import tempfile
import unittest
from pathlib import Path

from .recovery import Effects, Witness


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = Witness(self.root / "journal", self.root / "head", "example")

    def test_gap_and_rollback(self):
        self.log.append("deny", "rev", {"scope": "read"})
        saved = self.log.path.read_bytes()
        self.log.append("deny", "grant", {"scope": "export"})
        tail = self.log.path.read_bytes()[len(saved) :]
        for data in (
            b"",
            saved,
            tail,
            tail + saved,
            saved + saved,
            saved + tail + b"x",
        ):
            (self.root / "stale").write_bytes(data)
            with self.assertRaises(ValueError):
                self.log.verify(self.root / "stale")

    def test_reserve_and_alias(self):
        item = {"scope": "scope", "reserve": 3}
        Effects(self.log).arm("one", item)
        with self.assertRaisesRegex(ValueError, "reserve mismatch"):
            Effects(self.log).frozen({"one": dict(item, reserve=1)})
        with self.assertRaisesRegex(ValueError, "reconcile only"):
            Effects(self.log).arm("two", item)
        self.assertEqual(len(self.log.verify()), 1)

    def test_previous_writer(self):
        self.log.append("writer", "new", {"scope": "new"}, 2)
        with self.assertRaisesRegex(ValueError, "generation"):
            self.log.append("deny", "stale", {"scope": "old"}, 1)
        self.assertEqual(len(self.log.verify()), 1)

    def test_independent_head(self):
        self.log.append("deny", "rev", {"scope": "read"})
        (self.log.heads / "1").write_text("0" * 64)
        with self.assertRaisesRegex(ValueError, "head"):
            self.log.verify()
