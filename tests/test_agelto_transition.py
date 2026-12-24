"""Protect the D18 baseline independently of the current distribution manifest."""
import hashlib
import json
from pathlib import Path
import unittest
import zipfile

from benchmarks.agelto_inventory import ROOT, changes, selected, verify
from ops.scratch import Scratch


class AgeltoTransition(unittest.TestCase):
    def test_d18_v1(self):
        # A breaking contract must coexist under a new name through the rollback window.
        for path, digest in {
            "adapters/host/host-ingest.json": "48ae3774197ec148903d4748d009e266ea2447c5412cefd8d8083b298a63766c",
            "adapters/host/host-response.json": "f1751633e2d7d350253c059c75cbfac52eff9016f3a00053b266de0915bc0499",
            "adapters/host/host-read.json": "b763fbd893fa45a9c9bca8136a5d22a079f2fc115a5ceeaa37c7b9e0250708f3",
            "schemas/v1/address.json": "b4e951f0ef44013dbbd49450886296f86e4387dc6a1e89c8de4f1d29c2031546",
        }.items():
            self.assertEqual(hashlib.sha256((ROOT/path).read_bytes()).hexdigest(), digest, path)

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
