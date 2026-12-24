"""Protect the D18 baseline independently of the current distribution manifest."""
import hashlib
import json
from pathlib import Path
import unittest
import zipfile

from integrations.agelto.inventory import ROOT, changes, selected, verify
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
