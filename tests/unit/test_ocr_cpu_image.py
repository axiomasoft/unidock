"""TASK-0020 checks for the pinned, opt-in CPU OCR sidecar."""

import os
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]


class CpuOcrImageTests(unittest.TestCase):
    def test_control_files_are_inside_the_pinned_tesseract_tree(self):
        entries = (ROOT / "engines/tesseract/control.lock").read_text().splitlines()
        self.assertIn("tess/usr/bin/tesseract", {line.split()[1] for line in entries})
        for line in entries:
            _, path = line.split()
            self.assertTrue(path.startswith("tess/usr/"), path)

    def test_profile_requires_real_recognition(self):
        overlay = yaml.safe_load((ROOT / "deploy/profiles/cpu-ocr-local.yaml").read_text())
        worker = overlay["services"]["ocr-cpu"]
        self.assertEqual(worker["network_mode"], "none")
        self.assertEqual(worker["cap_drop"], ["ALL"])
        self.assertTrue(worker["read_only"])
        self.assertIn("engines.tesseract.probe", worker["healthcheck"]["test"])
        self.assertNotIn("ocr-cpu", yaml.safe_load((ROOT / "deploy/compose.yaml").read_text())["services"])

    def test_isolation_failure_never_falls_back_to_unrestricted_execution(self):
        from adapters.ocr.engines import worker

        with (
            patch.dict(os.environ, {"FS_TESSERACT_SANDBOX": "landlock"}),
            patch("adapters.ocr.engines.tess_sandbox.verify", side_effect=ValueError("filter mismatch")),
            patch.object(worker.subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(ValueError, "filter mismatch"):
                worker.run("tesseract", ["/tesseract"], tess_lang="rus")
            run.assert_not_called()

    def test_ci_recognizes_an_image_only_pdf(self):
        ci = (ROOT / ".github/workflows/ci-ops-security.yml").read_text()
        self.assertIn("bash engines/tesseract/image.sh --fetch", ci)
        self.assertIn("bash tests/verify/verify_ocr_cpu.sh", ci)
        smoke = (ROOT / "tests/verify/verify_ocr_cpu.sh").read_text()
        self.assertIn("exec -T ocr-cpu python3 -B -m engines.tesseract.probe", smoke)
        self.assertIn("out ocr ", (ROOT / ".github/workflows/ci.yml").read_text())
