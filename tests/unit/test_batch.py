"""Client invariants that should fail before disclosing a page or invoking Docker."""

import json
import unittest
from io import BytesIO
from pathlib import Path

from adapters.batch.client import consume, process
from adapters.batch.inventory import DIRECTORY, inventory, opened
from ops.scratch import Scratch


class Directory(unittest.TestCase):
    def test_stable_occurrences_and_parent_replacement(self):
        with Scratch() as work:
            folder = Path(work)
            root = folder / "inputs"
            sub = root / "sub"
            sub.mkdir(parents=True)
            (sub / "copy").write_bytes(b"same")
            (root / "a").write_bytes(b"same")
            with opened(root, DIRECTORY) as fd:
                a, b = inventory(fd, root)
                self.assertEqual(list(inventory(fd, root)), [a, b])
                self.assertEqual(b["duplicate_of"], a["id"])
                self.assertNotEqual(b["id"], a["id"])
                sub.rename(folder / "outside")
                sub.symlink_to(folder / "outside")
                self.assertEqual(process(fd, b, [], folder)["stage"], "inventory")
                (root / "a").write_bytes(b"else")
                self.assertEqual(process(fd, a, [], folder)["reason"], "changed")
                self.assertNotEqual(next(inventory(fd, root))["id"], a["id"])


class Pages(unittest.TestCase):
    def setUp(self):
        work = Scratch()
        self.addCleanup(work.cleanup)
        self.dest = Path(work.name) / "pages"
        self.header = dict(receipt=dict(state="accepted", rev="r"), replay=False)
        addr = dict(snap="s", space="p", part="t", rev="r", selector=dict(kind="record", path=["1"]))
        self.page = dict(
            state="page",
            inventory="complete",
            expected=1,
            snap="s",
            space="p",
            reader="v",
            reason=None,
            rev="r",
            part=dict(id="t", state="stored", format="xls", blocks=1, ordinal=0),
            items=[dict(address=addr, value=dict(row=1))],
            next=None,
        )

    def decode(self, *pages):
        stream = BytesIO(b"".join(json.dumps(r).encode() + b"\n" for r in (self.header, *pages)))
        return consume(stream, dict(counts=dict(stored=0, gap=0, empty=0)), self.dest)

    def test_truncation_wrong_snapshot_and_skipped_block(self):
        for page in [
            dict(self.page, expected=2),
            dict(self.page, snap="other"),
            dict(self.page, part=dict(self.page["part"], blocks=2)),
            dict(self.page, next=dict(snap="s", ordinal=0, block=3, index=0)),
        ]:
            with self.assertRaises(ValueError):
                self.decode(page)
            self.assertFalse(self.dest.exists())

    def test_revocation_after_first_page(self):
        page = dict(self.page, expected=2, next=dict(snap="s", ordinal=1, block=0, index=0))
        result = self.decode(page, dict(stage="read", error="Denied"))
        self.assertEqual(result["state"], "unavailable")
        self.assertFalse(self.dest.exists())

    def test_partial_inventory_is_not_complete(self):
        result = self.decode(dict(self.page, inventory="partial", expected=None, reason="limit"))
        self.assertEqual((result["state"], result["known"], result["expected"]), ("partial", 1, None))
