"""Offline corruption and isolation checks. Only disposable copies are modified."""

import gzip
import io
import os
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest.mock import patch

from benchmarks.corpus import ARCHIVE, CORPUS, PROFILE, prepare, publish, scan
from benchmarks.corpus.regression import evidence
from benchmarks.corpus.run import expand
from benchmarks.corpus.score import compare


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

    @patch("benchmarks.corpus.core.shutil.disk_usage")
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

    def test_zip_boundaries(self):
        def pack(**entries):
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as archive:
                for name, body in entries.items():
                    archive.writestr(name, body)
            return stream.getvalue()

        inner = pack(first=b"abc", second=b"def")
        outer = pack(**{"inner.zip": inner})
        staged = {}
        self.assertEqual(expand(outer[:-22], set(), staged)["state"], "missing_directory")
        self.assertFalse(staged)
        with patch.dict(PROFILE, depth=1):
            self.assertEqual(expand(outer, set(), staged)["entries"][0]["state"], "depth_limit")
        with patch.dict(PROFILE, entries=2):
            self.assertEqual(expand(outer, set(), staged)["entries"][0]["state"], "entry_limit")
        self.assertFalse(staged)
        with patch.dict(PROFILE, expanded=len(inner) + 3):
            records = expand(outer, set(), staged)["entries"]
            self.assertEqual([r["state"] for r in records], ["nested", "read", "size_limit"])
        self.assertEqual(staged, {(0, 0): b"abc"})

    def test_biff_value_and_address(self):
        from benchmarks.office.biff_check import matches, number

        self.assertEqual(number(bytes.fromhex("0100f83f"), True), 0.015)
        raw = bytes.fromhex("7e020a00000000000000aa000000")
        span = [0, len(raw), 0x27E, 0]
        cell = dict(
            cell="A1",
            type="n",
            style=0,
            sst_index=None,
            merge_origin=None,
            formula=None,
            cache=dict(state="present", lexeme="42"),
        )
        row = dict(row=1, cells={"A1": cell}, raw={"A1": raw.hex()}, ranges={"A1": span})
        expected = (0, 0, "n", 42, None, None, span)
        self.assertTrue(matches(row, "A1", expected, raw, []))
        for field, value in [
            ("cell", "B1"),
            ("style", 1),
            ("type", "d"),
            ("cache", dict(state="present", lexeme="41")),
        ]:
            with patch.dict(cell, {field: value}):
                self.assertFalse(matches(row, "A1", expected, raw, []))
        self.assertFalse(matches(row, "A1", expected, raw[:-1], []))

    def test_addressed_values(self):
        def number(n):
            return dict(formula=None, type="n", cache=dict(state="present", lexeme=str(n))), None

        parts = [dict(address="sheet:1", rows={"1": [10, 20, None, 0, 9]})]
        values = {("sheet1", k + "1"): number(v) for k, v in zip("ABCD", [20, 10, 9, 0], strict=False)}
        counts, _ = compare(parts, values)
        self.assertEqual(counts, dict(fields=4, wrong=2, correct=1, missing=1))


class RegressionTests(unittest.TestCase):
    def test_equal_totals_do_not_hide_a_different_file(self):
        rows = [
            dict(
                code=key, format="xls", sha=key, result="accepted", stats=dict(correct=i, sender_us_1=1, sender_us_2=2)
            )
            for i, key in enumerate(("a", "b"))
        ]
        report = dict(
            protocol="test",
            inventory={},
            tools={},
            rows=rows,
            totals={"all": {"correct": 1}},
            passes=[{"content": "same"}, {"content": "same"}],
        )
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
