"""Offline corruption and isolation checks. Only disposable copies are modified."""
import gzip
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import warnings
import zipfile

from check_regression import evidence
from corpus import ARCHIVE, CORPUS, prepare, publish, scan
from corpus_run import expand
from corpus_score import compare


class ImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.umask(0o077)
        cls.index, cls.files = scan(ARCHIVE, True)
        cls.key = next(k for k in cls.files if k.endswith(".gz"))

    def reject(self, files, message):
        with tempfile.TemporaryDirectory(dir=CORPUS, prefix=".tmp-") as tmp:
            base = Path(tmp)
            previous = base / "previous"
            previous.write_text("unchanged")
            with self.assertRaisesRegex(ValueError, message):
                publish(base, files)
            self.assertEqual(list(base.iterdir()), [previous])
            self.assertEqual(previous.read_text(), "unchanged")

    def test_cache(self):
        with tempfile.TemporaryDirectory(dir=CORPUS, prefix=".tmp-") as tmp:
            root = prepare(destination=Path(tmp))
            paths = list(root.glob("*/*"))
            self.assertEqual(len(paths), 71 + 15)
            book = root / "common/MIX-XLSX-001.xlsx"
            before = book.read_bytes()
            stamp = book.stat().st_mtime_ns
            prepare(destination=root)
            self.assertEqual(book.stat().st_mtime_ns, stamp)
            book.chmod(0o600)
            book.write_bytes(b"x" * len(before))
            book.chmod(0o400)
            prepare(destination=root)
            self.assertEqual(book.read_bytes(), before)
            book.unlink()
            book.symlink_to(ARCHIVE / self.key)
            with self.assertRaisesRegex(ValueError, "unsafe"):
                prepare(destination=root)

    def test_missing(self):
        missing = dict(self.files)
        del missing[self.key]
        self.reject(missing, "missing or mismatched")

    def test_mismatch(self):
        self.reject({**self.files, self.key: gzip.compress(b"different")}, "missing or mismatched")

    def test_duplicate(self):
        self.reject({**self.files, self.key + ".gz": self.files[self.key]}, "ambiguous")

    def test_extra(self):
        self.reject({**self.files, self.key + ".gz": gzip.compress(b"extra")}, "extra sources")

    def test_gzip_eof(self):
        self.reject({**self.files, self.key: self.files[self.key][:-1]}, "gzip")

    def test_repack(self):
        changed = gzip.compress(gzip.decompress(self.files[self.key]), mtime=123)
        self.reject({**self.files, self.key: changed}, "unexpected inventory")

    def test_rights(self):
        key = "evaluator/common/manifest.json"
        self.reject({**self.files, key: self.files[key].replace(b"synthetic", b"unknown")}, "manifest SHA")

    def test_broken_link(self):
        key = next(k for k in self.files if k.startswith("evaluator/acts/"))
        self.reject({**self.files, key: b'{"id":"wrong"}'}, "broken link")

    @patch("corpus.shutil.disk_usage")
    def test_space(self, usage):
        usage.return_value.free = 1
        self.reject(self.files, "free space")

    def test_published(self):
        with tempfile.TemporaryDirectory(dir=CORPUS, prefix=".tmp-") as tmp:
            base = Path(tmp)
            self.assertEqual(publish(base, self.files, strict=True), "published")
            self.assertEqual(publish(base, self.files, strict=True), "unchanged")
            path = base / "archive" / self.key
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "unsafe"):
                publish(base, self.files, strict=True)
            path.unlink()
            path.symlink_to(ARCHIVE / self.key)
            with self.assertRaisesRegex(ValueError, "symlink"):
                publish(base, self.files, strict=True)


class ReportTests(unittest.TestCase):
    def test_members(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive, warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            for name in ("../escape", "same", "same", "last"):
                archive.writestr(name, name)
        members = expand(buf.getvalue(), set())["entries"]
        self.assertEqual([m["state"] for m in members], ["unsafe", "read", "duplicate", "read"])
        self.assertEqual([m["origin"] for m in members], [[0], [1], [2], [3]])

    def test_addressed_values(self):
        def number(n):
            return dict(formula=None, type="n", cache=dict(state="present", lexeme=str(n))), None
        parts = [dict(address="sheet:1", rows={"1": [10, 20, None, 0, 9]})]
        values = {("sheet1", k+"1"): number(v) for k, v in zip("ABCD", [20, 10, 9, 0])}
        counts, _ = compare(parts, values)
        self.assertEqual(counts, dict(fields=4, wrong=2, correct=1, missing=1))


class RegressionTests(unittest.TestCase):
    def test_equal_totals_do_not_hide_a_different_file(self):
        rows = [dict(code=key, format="xls", sha=key, result="accepted",
                     stats=dict(correct=i, sender_us_1=1, sender_us_2=2))
                for i, key in enumerate(("a", "b"))]
        report = dict(protocol="test", inventory={}, tools={}, rows=rows,
                      totals={"all": {"correct": 1}},
                      passes=[{"content": "same"}, {"content": "same"}])
        baseline = evidence(report)
        rows[0]["stats"]["sender_us_2"] += 1
        self.assertEqual(evidence(report), baseline)
        rows[0]["stats"], rows[1]["stats"] = rows[1]["stats"], rows[0]["stats"]
        self.assertNotEqual(evidence(report)["per_file_sha256"], baseline["per_file_sha256"])
        report["passes"][1]["content"] = "changed"
        with self.assertRaisesRegex(ValueError, "replay"):
            evidence(report)


if __name__ == "__main__":
    unittest.main()
