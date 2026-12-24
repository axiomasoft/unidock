"""Protect the D18 baseline independently of the current distribution manifest."""
import hashlib
import json
from pathlib import Path
import unittest
import zipfile

from integrations.agelto.inventory import changes, selected, verify
from ops.scratch import Scratch


class AgeltoTransition(unittest.TestCase):
    def test_source_scope(self):
        for name in ("app/Services/Procurement/Prepare/Tools/PageBatchOcr.php",
                     "resources/estimates/ai/prompts/extraction-rows/0-extraction-rows.md",
                     "tools/estimates-kit/src/position_manifest.rs", "tools/paddle-ocr/recognize.py"):
            self.assertTrue(selected(name))
        for name in (".env", "tests/Fixtures/fixture.key", "resources/proxies/list.json",
                     "resources/corpus/common/gold/example.json", "docker/php/certs/test.pem"):
            self.assertFalse(selected(name))

    def test_delta(self):
        name = "app/Services/Procurement/Prepare/Tools/PageBatchOcr.php"
        self.assertEqual(changes({"old": 1, name: 2}, {"new": 1, name: 3}),
                         dict(added=1, removed=1, modified=1, core=1))

    def test_snapshot_readback(self):
        digest = hashlib.sha256(b"ok").hexdigest()
        index = json.dumps({"files": {"app/a.php": ["100644", "a", digest]}}).encode()
        with Scratch() as tmp:
            path = Path(tmp)/"test.zip"
            for body in (b"ok", b"changed", None):
                with zipfile.ZipFile(path, "w") as archive:
                    archive.writestr("inventory.json", index)
                    if body:
                        archive.writestr("app/a.php", body)
                if body == b"ok":
                    verify(path, index)
                else:
                    with self.assertRaises((ValueError, KeyError)):
                        verify(path, index)

    def test_shadow_queue_isolation_and_rollback(self):
        from integrations.agelto.shadow import ShadowQueue

        def make_job(rev="r1", member=1, row=1):
            addr = dict(v=1, space="sp", rev=rev, snap="sn", part=f"part{member + 1}",
                        ref=f"part{member + 1}-row{row}", selector=dict(kind="record", path=[str(row)]))
            receipt = dict(state="accepted", rev=rev)
            item = dict(address=addr, value=dict(
                tag="Position", member=member, row=row,
                path="/Document[1]/Chapters[1]/Chapter[1]/Position[1]",
                attributes={"Number": "1", "Caption": "Work", "Units": "m", "Quantity": "2"},
                chapter_attributes={"Caption": "Ch1"},
                quantities=[],
                nodes_v1=[dict(path="/Document[1]/Chapters[1]/Chapter[1]/Position[1]/PriceCurr[1]",
                               attributes={"Value": "10.50"})],
            ))
            return receipt, addr, item

        r_a, a_a, it_a = make_job(rev="r1")
        r_b, a_b, it_b = make_job(rev="r2")
        items = {"r1": it_a, "r2": it_b}
        calls = []

        def fake_read(receipt, query):
            calls.append(receipt["rev"])
            return dict(state="item", rev=receipt["rev"], snap="sn", space="sp", item=items[receipt["rev"]])

        # Disabled by default
        q_off = ShadowQueue()
        self.assertEqual(q_off.enqueue("k1", r_a, a_a, ("zip", 0)), "enqueued")
        res_off = q_off.process(fake_read, lambda c: True)
        self.assertEqual(res_off["k1"]["state"], "skipped_disabled")
        self.assertEqual(calls, [])

        # Enabled: branch 0 revoked, branch 1 allowed (same file SHA, separate occurrence chains)
        q = ShadowQueue(enabled=True)
        self.assertEqual(q.enqueue("branch-0", r_a, a_a, ("zip", 0)), "enqueued")
        self.assertEqual(q.enqueue("branch-0", r_a, a_a, ("zip", 0)), "duplicate")
        self.assertEqual(q.enqueue("branch-1", r_b, a_b, ("zip", 1)), "enqueued")
        self.assertEqual(q.enqueue("conflict-k", r_a, a_a, ("zip", 0)), "enqueued")
        self.assertEqual(q.enqueue("conflict-k", r_b, a_b, ("zip", 1)), "conflict")
        res = q.process(fake_read, lambda chain: chain != ("zip", 0))
        self.assertEqual(res["branch-0"]["state"], "denied")
        self.assertEqual(res["branch-1"]["state"], "compared")
        self.assertEqual(res["conflict-k"]["state"], "conflict")
        self.assertEqual(calls, ["r2"])

        # Lost-response reconciliation avoids duplicate read
        q_rec = ShadowQueue(enabled=True)
        q_rec.enqueue("lost-1", r_a, a_a, ("direct",))
        res_rec = q_rec.process(fake_read, lambda c: True, status_check=lambda k: "accepted_reconciled")
        self.assertEqual(res_rec["lost-1"]["state"], "reconciled")
        self.assertEqual(calls, ["r2"])

        # Rollback stops remaining jobs cleanly
        q_rec.enqueue("after-rollback", r_b, a_b, ("direct",))
        q_rec.rollback()
        res_rb = q_rec.process(fake_read, lambda c: True)
        self.assertEqual(res_rb["after-rollback"]["state"], "skipped_disabled")
        self.assertEqual(calls, ["r2"])
