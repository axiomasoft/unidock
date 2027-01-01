"""Contract between the disposable OCR benchmark and the trial operator commands."""

import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from benchmarks.ocr import ocr_layer as trial
from ops.scratch import Scratch


class TrialLayerTest(unittest.TestCase):
    def setUp(self):
        self.address = {"snap": "s1", "part": "part1", "ref": "part1-row1"}
        self.status = {
            "layer": "ocr",
            "method": "a" * 64,
            "sha256": "b" * 64,
            "address": self.address,
            "page": 1,
            "state": "done",
            "quality": "silver",
        }

    def test_run_uses_the_structural_page_and_respects_the_cap(self):
        with Scratch() as tmp, patch.object(trial, "app", return_value=self.status) as invoke:
            folder = Path(tmp)
            row = {"details": "export", "snap": "s1", "items": 2}
            pages = []
            for n in (1, 2):
                item = {"address": self.address, "value": {"page": n}}
                pages.append(json.dumps({"part": {"reason": "pdf_structure_only"}, "items": [item]}))
            (folder / "export").write_text("\n".join(pages))
            self.assertEqual(list(trial._run_pages(folder, [row], 1)), [self.status])
            invoke.assert_called_once_with("library", "local", "ocr", "run", "s1", "1")
            invoke.return_value = dict(self.status, state="unavailable")
            with self.assertRaisesRegex(ValueError, "OCR publication"):
                list(trial._run_pages(folder, [row], 1))

    def test_read_checks_every_page_not_only_first_chunk(self):
        def chunk(name, row, following):
            item = {"observation": {"kind": name}, "method": self.status["method"], "row": row}
            return dict(self.status, items=[item], next=following)

        first, last = chunk("region", 1, 2), chunk("word", 2, None)
        with patch.object(trial, "app", side_effect=[first, last]) as invoke:
            self.assertEqual(trial._points(self.status), {"region": first["items"][0], "word": last["items"][0]})
            invoke.assert_called_with("library", "local", "ocr", "read", "s1", "1", self.status["method"], "2")
        for bad in [dict(last, sha256="wrong"), dict(last, next=2), dict(last, method="wrong")]:
            with patch.object(trial, "app", side_effect=[first, bad]), self.assertRaises(ValueError):
                trial._points(self.status)

    def test_denial_is_not_a_transport_failure(self):
        for message in ["Denied", "Unavailable"]:
            error = subprocess.CalledProcessError(1, ["test"], output="", stderr=f"Error: {message}\n")
            with patch.object(trial, "app", side_effect=error):
                if message == "Denied":
                    trial._expect_denied("host", self.status)
                else:
                    with self.assertRaises(ValueError):
                        trial._expect_denied("host", self.status)
