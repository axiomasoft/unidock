"""Unit tests for multivolume archive detection and member-name/duplicate policies."""

import io
import unittest
import warnings
import zipfile

from adapters.batch.archives import (
    RAR4_MAGIC,
    RAR5_MAGIC,
    ZIP_SPLIT_MAGIC,
    audit_zip_members,
    decode_member_name,
    detect_multivolume,
    group_multivolume_sets,
)
from adapters.batch.inventory import DIRECTORY, inventory, opened, signature


class ArchivePolicyTests(unittest.TestCase):
    def test_detect_multivolume_by_name_and_magic(self):
        for path, kind, vol in [
            ("doc.z01", "zip_split", 1),
            ("doc.zip.002", "zip_split", 2),
            ("dump.part1.rar", "rar_part", 1),
            ("dump.part03.rar", "rar_part", 3),
            ("old.r00", "rar_legacy", 0),
            ("big.7z.001", "7z_split", 1),
            ("raw.001", "generic_split", 1),
        ]:
            info = detect_multivolume(path)
            self.assertTrue(info.is_multivolume, path)
            self.assertEqual(info.kind, kind, path)
            self.assertEqual(info.volume_index, vol, path)
        self.assertFalse(detect_multivolume("normal.zip").is_multivolume)
        self.assertTrue(detect_multivolume("data.bin", ZIP_SPLIT_MAGIC + b"123").is_multivolume)
        rar4_vol = RAR4_MAGIC + b"\x00\x73\x00" + (1).to_bytes(2, "little") + b"\x00\x00"
        self.assertTrue(detect_multivolume("a.rar", rar4_vol).is_multivolume)
        # RAR5: 8-byte magic + 4-byte CRC32 + vint header_size(4) + type(1=MAIN) + hdr_flags(0) + archive_flags(1=VOLUME)
        rar5_vol = RAR5_MAGIC + b"\x00\x00\x00\x00" + bytes([4, 1, 0, 1, 0, 0, 0, 0])
        rar5_single = RAR5_MAGIC + b"\x00\x00\x00\x00" + bytes([4, 1, 0, 0, 0, 0, 0, 0])
        self.assertTrue(detect_multivolume("a.rar", rar5_vol).is_multivolume)
        self.assertEqual(detect_multivolume("a.rar", rar5_vol).kind, "rar5_volume_flag")
        self.assertFalse(detect_multivolume("a.rar", rar5_single).is_multivolume)
        self.assertEqual(signature(ZIP_SPLIT_MAGIC + b"x"), "zip_split")
        self.assertEqual(signature(RAR4_MAGIC + b"x"), "rar")
        self.assertEqual(signature(b"7z\xbc\xaf\x27\x1c\x00"), "7z")

    def test_inventory_populates_multivolume_only_when_detected(self):
        from pathlib import Path

        from ops.scratch import Scratch

        with Scratch() as work:
            root = Path(work)
            (root / "normal.txt").write_bytes(b"hello")
            (root / "dump.part1.rar").write_bytes(b"part1")
            with opened(root, DIRECTORY) as fd:
                rows = {r["path"]: r for r in inventory(fd, root)}
            self.assertNotIn("multivolume", rows["normal.txt"])
            self.assertTrue(rows["dump.part1.rar"]["multivolume"]["is_multivolume"])
            self.assertEqual(rows["dump.part1.rar"]["multivolume"]["volume_index"], 1)

    def test_group_multivolume_sets_reports_gaps(self):
        groups = group_multivolume_sets(
            [
                "dir/a.part1.rar",
                "dir/a.part3.rar",
                "dir/b.7z.001",
                "dir/b.7z.002",
                "dir/single.zip",
            ]
        )
        self.assertEqual(len(groups), 2)
        self.assertEqual(groups["dir/a"]["missing_volumes"], [2])
        self.assertFalse(groups["dir/a"]["complete"])
        self.assertTrue(groups["dir/b.7z"]["complete"])

    def test_decode_member_name_encodings_and_traversal(self):
        utf = decode_member_name("смета.xlsx".encode(), 0x0800)
        self.assertEqual(
            (utf["name"], utf["encoding"], utf["encoding_guessed"], utf["unsafe"]),
            ("смета.xlsx", "UTF-8", False, False),
        )
        cp866 = decode_member_name("смета_итог.txt".encode("cp866"), 0)
        self.assertEqual(cp866["encoding"], "cp866")
        self.assertTrue(cp866["encoding_guessed"])
        self.assertEqual(cp866["name"], "смета_итог.txt")
        cp1251 = decode_member_name("смета_итог.txt".encode("cp1251"), 0)
        self.assertEqual(cp1251["encoding"], "cp1251")
        self.assertTrue(cp1251["encoding_guessed"])
        self.assertEqual(cp1251["name"], "смета_итог.txt")
        bad = decode_member_name(b"../escape.txt", 0)
        self.assertTrue(bad["unsafe"])

    def test_audit_zip_duplicate_policies(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf, warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            zf.writestr("A.xml", b"1")
            zf.writestr("a.xml", b"2")
        raw = buf.getvalue()
        rejected = audit_zip_members(raw, duplicate_policy="reject")
        self.assertEqual(rejected["state"], "rejected")
        self.assertEqual(rejected["entries"][1]["status"], "duplicate_rejected")
        kept = audit_zip_members(raw, duplicate_policy="keep_first_with_gap")
        self.assertEqual(kept["state"], "ok")
        self.assertEqual(kept["entries"][1]["status"], "duplicate_skipped")
        self.assertEqual(kept["entries"][1]["duplicate_of"], 0)
        split = audit_zip_members(ZIP_SPLIT_MAGIC + b"xxxx")
        self.assertEqual(split["state"], "multivolume")


if __name__ == "__main__":
    unittest.main()
