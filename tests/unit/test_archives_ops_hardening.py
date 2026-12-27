"""Unit tests for Part 3 hardening: batch archives, OCR socket server, manifest traversal, and ops."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import stat
import struct
import time
import unittest
from unittest.mock import patch
import zipfile

from adapters.batch.archives import (
    audit_zip_members,
    decode_member_name,
    detect_multivolume,
    group_multivolume_sets,
)
from adapters.common.onnx_factory import verify_sha256sums_manifest
from adapters.ocr.engines import worker
from adapters.ocr.service import socket_server
from ops import doctor, seed, volumes
from ops.scratch import Scratch

ROOT = Path(__file__).resolve().parents[2]


def _zip_with_mode(name: str, payload: bytes, unix_mode: int, compress_type: int = zipfile.ZIP_STORED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compress_type) as zf:
        zi = zipfile.ZipInfo(name)
        zi.external_attr = (unix_mode & 0xFFFF) << 16
        zf.writestr(zi, payload, compress_type=compress_type)
    return buf.getvalue()


class BatchArchivesHardeningTests(unittest.TestCase):
    def test_multivolume_digit_cap_and_gap_scan_dos_resistance(self) -> None:
        self.assertFalse(detect_multivolume("bomb.part999999999.rar").is_multivolume)
        self.assertFalse(detect_multivolume("bomb.z999999999").is_multivolume)
        self.assertTrue(detect_multivolume("ok.part99999.rar").is_multivolume)

        groups = group_multivolume_sets(["dir/x.part1.rar", "dir/x.part99999.rar"])
        g = groups["dir/x"]
        self.assertFalse(g["complete"])
        self.assertEqual(g["missing_count"], 99997)
        self.assertEqual(len(g["missing_volumes"]), 256)
        self.assertEqual(g["missing_volumes"][:3], [2, 3, 4])

    def test_decode_member_name_invalid_utf8_drives_empty_segments_and_bidi(self) -> None:
        bad_utf8 = decode_member_name(b"\xff\xfeinvalid.txt", 0x0800)
        self.assertTrue(bad_utf8["invalid_utf8"])
        self.assertTrue(bad_utf8["unsafe"])

        for bad_name in (
            b"C:evil.txt",
            b"D:/Windows/system.ini",
            b"dir//double_slash.txt",
            "safe_\u202efdp.exe".encode("utf-8"),
            "iso_\u2066hidden.txt".encode("utf-8"),
        ):
            res = decode_member_name(bad_name, 0x0800)
            self.assertTrue(res["unsafe"], bad_name)

        self.assertFalse(decode_member_name(b"sub/dir/report.pdf", 0x0800)["unsafe"])

    def test_audit_zip_rejects_symlinks_fifos_devices_and_zip_bombs(self) -> None:
        sym_zip = _zip_with_mode("link.txt", b"/etc/passwd", stat.S_IFLNK | 0o777)
        res_sym = audit_zip_members(sym_zip)
        self.assertEqual(res_sym["state"], "rejected")
        self.assertTrue(any(g.startswith("unsafe_member_mode:") for g in res_sym["gaps"]))

        fifo_zip = _zip_with_mode("pipe", b"", stat.S_IFIFO | 0o600)
        self.assertEqual(audit_zip_members(fifo_zip)["state"], "rejected")

        dev_zip = _zip_with_mode("blk", b"", stat.S_IFBLK | 0o600)
        self.assertEqual(audit_zip_members(dev_zip)["state"], "rejected")

        # High compression ratio zip bomb (256 KiB of zeros compressed to ~300 bytes -> ratio > 500x).
        bomb_zip = _zip_with_mode("zeros.bin", b"\x00" * (256 * 1024), stat.S_IFREG | 0o644, zipfile.ZIP_DEFLATED)
        res_bomb = audit_zip_members(bomb_zip, max_compression_ratio=50.0)
        self.assertEqual(res_bomb["state"], "rejected")
        self.assertTrue(any(g.startswith("zip_bomb_ratio:") for g in res_bomb["gaps"]))

        # Total uncompressed bytes cap.
        res_size = audit_zip_members(bomb_zip, max_compression_ratio=10_000.0, max_total_uncompressed_bytes=1024)
        self.assertEqual(res_size["state"], "rejected")
        self.assertTrue(any(g.startswith("zip_uncompressed_limit_exceeded:") for g in res_size["gaps"]))

        # Max entries cap.
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for i in range(10):
                zf.writestr(f"f{i}.txt", b"x")
        res_cnt = audit_zip_members(buf.getvalue(), max_entries=5)
        self.assertEqual(res_cnt["state"], "rejected")
        self.assertTrue(any(g.startswith("zip_entry_limit_exceeded:") for g in res_cnt["gaps"]))


class OcrSocketAndOpsHardeningTests(unittest.TestCase):
    def test_socket_server_peercred_unsigned_uids_umask_and_stream_deadline(self) -> None:
        # High unsigned UID >= 2^31 unpacks positively via "iII".
        high_uid = 3_000_000_000
        raw = struct.pack("iII", 1234, high_uid, 4000)
        pid, uid, gid = socket_server.unpack_peercred(raw)
        self.assertEqual((pid, uid, gid), (1234, high_uid, 4000))

        # Configurable allowed UIDs.
        self.assertEqual(socket_server.allowed_peer_uids(), frozenset({os.geteuid(), 33}))
        with patch.dict(os.environ, {"FS_OCR_ALLOWED_UIDS": "33, 1001"}):
            self.assertEqual(socket_server.allowed_peer_uids(), frozenset({33, 1001}))

        # Socket permissions are 0o600 by default and 0o660 when group_shared=True (never 0o666).
        with Scratch() as tmp:
            root = Path(tmp)
            p_priv = root / "ocr_priv.sock"
            with patch.object(socket_server, "verify", return_value="00" * 32):
                with socket_server.serve(p_priv):
                    self.assertEqual(stat.S_IMODE(p_priv.lstat().st_mode), 0o600)
                p_grp = root / "ocr_grp.sock"
                with socket_server.serve(p_grp, group_shared=True):
                    self.assertEqual(stat.S_IMODE(p_grp.lstat().st_mode), 0o660)
                p_sym = root / "ocr_sym.sock"
                p_sym.symlink_to(root / "target.sock")
                with self.assertRaisesRegex(ValueError, "socket_symlink_forbidden"):
                    with socket_server.serve(p_sym):
                        pass

            # Monotonic streaming deadline terminates slow-drip streams.
            payload = b"%PDF-1.7\n" + (b"A" * 4096)
            dest = root / "slow.pdf"
            with self.assertRaisesRegex(TimeoutError, "stream_deadline_exceeded"):
                worker.stream_pdf_to_path(
                    io.BytesIO(payload),
                    len(payload),
                    dest,
                    hashlib.sha256(payload).hexdigest(),
                    chunk_size=16,
                    deadline=time.monotonic() - 1.0,
                )

        # Per-request capture_stats isolates metrics from global worker.STATS.
        before_len = len(worker.STATS)
        with worker.capture_stats() as req_stats:
            worker._record_stat({"op": "test_op", "rss_kib": 128})
            self.assertEqual(len(req_stats), 1)
        self.assertEqual(len(worker.STATS), before_len)

    def test_manifest_traversal_seed_containment_and_standalone_witness_fail_closed(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            outside = root / "secret.txt"
            outside.write_bytes(b"topsecret")
            digest = hashlib.sha256(b"topsecret").hexdigest()
            sub = root / "models"
            sub.mkdir()
            (sub / "SHA256SUMS").write_text(f"{digest}  ../secret.txt\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "unsafe manifest path"):
                verify_sha256sums_manifest(sub)
            self.assertFalse(doctor._verify_sums(sub))

            # Absolute path in SHA256SUMS also rejected.
            (sub / "SHA256SUMS").write_text(f"{digest}  {outside}\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unsafe manifest path"):
                verify_sha256sums_manifest(sub)
            self.assertFalse(doctor._verify_sums(sub))

            # ops/seed.py rejects SQL files outside ROOT/extensions/.
            rogue_sql = root / "evil.sql"
            rogue_sql.write_text("SELECT 1;\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "extension seed outside extensions/"):
                seed.collect_seed_files([str(rogue_sql)])

        # ops/volumes.py fails closed when both witness_file and manifest['witness'] are missing.
        witness_actual = {
            "authority": "aaa  /store/denials\nbbb  /store/identity\n",
            "journal": "aaa  /store/denials\nccc  /store/space\nddd  /store/opens\n",
        }
        with patch.object(volumes, "_volume_witness", return_value=witness_actual):
            with self.assertRaisesRegex(ValueError, "missing_witness_verification"):
                volumes._verify_standalone_witness("p1", {"source": "old"}, None)
            # Explicit opt-out still works when requested.
            volumes._verify_standalone_witness("p1", {"source": "old"}, None, allow_missing_witness=True)

        # ops/verify_dm_flakey.sh routes through ops/scratch.py.
        script = (ROOT / "ops/verify_dm_flakey.sh").read_text(encoding="utf-8")
        self.assertIn("ops/scratch.py", script)
        self.assertNotIn("${REPO_ROOT}/tmp/dm-flakey-check", script)


if __name__ == "__main__":
    unittest.main()
