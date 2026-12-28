"""Cleanup scope and interruption of a local command."""

import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from ops import scratch


class Cleanup(unittest.TestCase):
    def setUp(self):
        outer = scratch.Scratch()
        self.addCleanup(outer.cleanup)
        self.root = Path(outer.name)
        self.base = self.root / "tmp"
        override = patch.object(scratch, "BASE", self.base)
        override.start()
        self.addCleanup(override.stop)

    def test_return_and_exception(self):
        for status in (0, 3):
            command = [
                sys.executable,
                "-B",
                "-c",
                "import tempfile,sys; from pathlib import Path; "
                "p = Path(tempfile.mkdtemp()); "
                "assert Path(sys.argv[1]) in p.parents; sys.exit(int(sys.argv[2]))",
                self.base,
                str(status),
            ]
            self.assertEqual(scratch.run(command), status)
            self.assertEqual(scratch.audit(), {})
        with self.assertRaises(FileNotFoundError):
            scratch.run([self.root / "missing"])
        self.assertEqual(scratch.audit(), {})

    def test_sweep_after_process_exit(self):
        work = scratch.Scratch()
        with work:
            name = work.path.name
            self.assertEqual(scratch.audit(clean=True), {name: "active"})
        code = (
            "from ops import scratch; import os, sys; from pathlib import Path; "
            "scratch.BASE = Path(sys.argv[1]); w = scratch.Scratch(); os._exit(7)"
        )
        self.assertEqual(subprocess.run([sys.executable, "-B", "-c", code, self.base]).returncode, 7)  # noqa: S603
        (stale,) = self.base.iterdir()
        other = self.base / "fs-12345678"
        other.mkdir(mode=0o700)
        link = self.base / "fs-abcdefgh"
        link.symlink_to(other)
        (stale / "work" / "outside").symlink_to(other)
        self.assertEqual(scratch.audit()[stale.name], "stale")
        self.assertEqual(
            scratch.audit(clean=True), {stale.name: "removed", other.name: "unmanaged", link.name: "unmanaged"}
        )
        self.assertTrue(link.is_symlink() and other.is_dir())

    def test_refuse_redirected_base(self):
        self.base.symlink_to(self.root)
        with self.assertRaises(OSError):
            scratch.audit(clean=True)
