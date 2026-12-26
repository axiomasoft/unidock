"""Unit tests for read-only environment and ML/TSR runtime doctor (`ops.doctor`)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import unittest

from ops import doctor
from ops.scratch import Scratch


class DoctorTests(unittest.TestCase):
    def test_missing_ml_env_fails_with_setup_hint(self) -> None:
        with Scratch() as tmp:
            missing_env = Path(tmp) / "no-such-env"
            rep = doctor.run_doctor(env_dir=missing_env)
            self.assertEqual(rep["schema"], "unidock-doctor/1")
            self.assertFalse(rep["ok"])
            self.assertFalse(rep["ml_runtime"]["ok"])
            self.assertFalse(rep["ml_runtime"]["present"])
            self.assertEqual(rep["ml_runtime"]["hint"], "./engines/learning/setup_cpu_env.sh")
            self.assertTrue(rep["data_and_safety"]["tools_example_fail_closed"])
            self.assertEqual(rep["data_and_safety"]["snapshots_manifest_count"], 71)

    def test_json_cli_emits_valid_structure(self) -> None:
        with Scratch() as tmp:
            missing_env = Path(tmp) / "missing-venv"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = doctor.main(["--json", "--env-dir", str(missing_env)])
            self.assertEqual(rc, 1)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["schema"], "unidock-doctor/1")
            for key in ("toolchain", "binaries", "ml_runtime", "data_and_safety"):
                self.assertIn(key, payload)
            self.assertIn("cpu_count", payload["toolchain"])


if __name__ == "__main__":
    unittest.main()
