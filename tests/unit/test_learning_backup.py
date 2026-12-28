"""Unit tests for T26: learning backup create/inspect/restore, security guards, anti-downgrade, Exact Unlearning union, cohort_guard, and rollback."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ops.scratch import Scratch
from tools.eval.snapshots import save_snapshot
from tools.learning import __main__ as learning_cli
from tools.learning.amendments import FileJournal
from tools.learning.backup import (
    BACKUP_STATE_FILE,
    RESTORE_AUDIT_FILE,
    BackupPolicy,
    DowngradeBlockedError,
    RestorePolicy,
    create_learning_backup,
    inspect_learning_backup,
    restore_learning_backup,
)

ROOT = Path(__file__).resolve().parents[2]
SNAP_SUMS = ROOT / "corpus/snapshots/SHA256SUMS"


def _populate_learning_root(base: Path, *, catalog_epoch: int = 2, revoked: list[str] | None = None) -> None:
    (base / "ws-dev/models/critic/v1").mkdir(parents=True, exist_ok=True)
    (base / "ws-dev/models/critic/v1/weights.bin").write_bytes(b"MODEL-WEIGHTS-V1")
    (base / "ws-dev/state.json").write_text(
        json.dumps(
            {
                "v": 1,
                "catalog_epoch": catalog_epoch,
                "catalog": {"critic_v2": {"version": "v1"}},
                "revoked_families": list(revoked or ()),
            }
        ),
        encoding="utf-8",
    )
    (base / "models").mkdir(parents=True, exist_ok=True)
    (base / "models/manifest.json").write_text('{"v":1}', encoding="utf-8")
    (base / "dev-cohort/snapshots").mkdir(parents=True, exist_ok=True)
    (base / "dev-cohort/intake-manifest.json").write_text(
        json.dumps({"documents": [{"family_id": "fam_dev_1"}]}),
        encoding="utf-8",
    )
    (base / "dev-cohort/local-cache").mkdir(parents=True, exist_ok=True)
    (base / "dev-cohort/local-cache/skip.tmp").write_bytes(b"SKIP-ME")
    (base / "dev-bundle/crops").mkdir(parents=True, exist_ok=True)
    (base / "dev-bundle/crops/c1.png").write_bytes(b"PNGDATA")
    (base / "dev-bundle/bundle.json").write_text(
        json.dumps(
            {
                "v": 1,
                "origins": {"o1": {"family": "fam_dev_1", "cohort": "development"}},
            }
        ),
        encoding="utf-8",
    )
    journal = FileJournal(base / "dev-bundle/journal.jsonl")
    for fam in revoked or ():
        journal.revoke(f"grant:{fam}", actor="test", family=fam)
    (base / "synthetic").mkdir(parents=True, exist_ok=True)
    (base / "synthetic/manifest.json").write_text('{"schema":"synthetic-crops/1","count":1}', encoding="utf-8")


def _write_raw_tar_gz(path: Path, entries: list[tuple[str, bytes, str]]) -> None:
    """Create a raw tar.gz with arbitrary member types ('file', 'symlink', 'dir')."""
    with (
        path.open("wb") as raw_fh,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz_fh,
        tarfile.open(fileobj=gz_fh, mode="w", format=tarfile.PAX_FORMAT) as tf,
    ):
        for name, payload, kind in entries:
            info = tarfile.TarInfo(name=name)
            if kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tf.addfile(info)
            else:
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))


class LearningBackupTests(unittest.TestCase):
    def test_round_trip_weights_only_and_extension_weights(self) -> None:
        sums_before = hashlib.sha256(SNAP_SUMS.read_bytes()).hexdigest()
        with Scratch() as tmp:
            root = Path(tmp)
            src = root / "src_learning"
            ext_root = root / "extensions"
            ext_weights = ext_root / "alpha_mod/w_dir"
            ext_weights.mkdir(parents=True)
            (ext_weights / "clf.bin").write_bytes(b"EXT-WEIGHTS")
            (ext_root / "alpha_mod/model.json").write_text(
                json.dumps({"weights_dir": "w_dir"}),
                encoding="utf-8",
            )
            _populate_learning_root(src, catalog_epoch=3, revoked=["fam_revoked_a"])

            archive = root / "weights.tar.gz"
            created = create_learning_backup(
                archive,
                learning_root=src,
                extensions_root=ext_root,
                policy=BackupPolicy(profile="weights-only", include_extension_weights=True),
                backup_epoch=2,
            )
            self.assertTrue(created["ok"])
            self.assertEqual(created["manifest"]["profile"], "weights-only")
            self.assertIn("extension-weights/alpha_mod", [it["path"] for it in created["manifest"]["items"]])
            self.assertNotIn("dev-cohort", [it["path"] for it in created["manifest"]["items"]])

            inspected = inspect_learning_backup(archive)
            self.assertTrue(inspected["ok"])
            self.assertEqual(inspected["revoked_families"], ["fam_revoked_a"])

            dst = root / "dst_learning"
            dry = restore_learning_backup(
                archive,
                target_root=dst,
                validation_snapshots_dir=None,
                policy=RestorePolicy(dry_run=True),
            )
            self.assertTrue(dry["dry_run"])
            self.assertFalse(dst.exists())

            restored = restore_learning_backup(
                archive,
                target_root=dst,
                validation_snapshots_dir=None,
                policy=RestorePolicy(dry_run=False),
            )
            self.assertTrue(restored["ok"])
            self.assertEqual((dst / "ws-dev/models/critic/v1/weights.bin").read_bytes(), b"MODEL-WEIGHTS-V1")
            self.assertEqual((dst / "extension-weights/alpha_mod/clf.bin").read_bytes(), b"EXT-WEIGHTS")
            self.assertTrue((dst / RESTORE_AUDIT_FILE).is_file())

        self.assertEqual(hashlib.sha256(SNAP_SUMS.read_bytes()).hexdigest(), sums_before)

    def test_round_trip_full_learning_skips_caches(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            src = root / "src"
            _populate_learning_root(src, catalog_epoch=4)
            archive = root / "full.tar.gz"
            create_learning_backup(archive, profile="full-learning", learning_root=src, backup_epoch=1)
            inspected = inspect_learning_backup(archive)
            paths = {f["path"] for f in inspected["manifest"]["files"]}
            self.assertIn("dev-bundle/crops/c1.png", paths)
            self.assertIn("synthetic/manifest.json", paths)
            self.assertFalse(any("local-cache" in p for p in paths))

    def test_rejects_corrupt_sha_traversal_symlink_and_bomb(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            src = root / "src"
            _populate_learning_root(src)
            archive = root / "ok.tar.gz"
            create_learning_backup(archive, profile="weights-only", learning_root=src)

            # Corrupt a payload file inside the archive.
            tampered = root / "tampered.tar.gz"
            with tarfile.open(archive, "r:gz") as inp:
                entries = []
                for m in inp.getmembers():
                    data = inp.extractfile(m).read() if m.isreg() else b""
                    if m.name == "ws-dev/models/critic/v1/weights.bin":
                        data = b"CORRUPTED-BYTES!"
                    entries.append((m.name, data, "file"))
            _write_raw_tar_gz(tampered, entries)
            with self.assertRaisesRegex(ValueError, "archive_sha256_mismatch"):
                inspect_learning_backup(tampered)

            # ZipSlip traversal member.
            slip = root / "slip.tar.gz"
            _write_raw_tar_gz(slip, [("../escape.txt", b"x", "file")])
            with self.assertRaisesRegex(ValueError, "path_traversal_blocked"):
                inspect_learning_backup(slip)

            # Symlink member.
            sym = root / "sym.tar.gz"
            _write_raw_tar_gz(sym, [("bad_link", b"", "symlink")])
            with self.assertRaisesRegex(ValueError, "archive_symlink_forbidden"):
                inspect_learning_backup(sym)

            # Bomb limit exceeded.
            with self.assertRaisesRegex(ValueError, "archive_bomb_bytes_limit_exceeded"):
                inspect_learning_backup(archive, max_uncompressed_bytes=64)

            with self.assertRaisesRegex(ValueError, "archive_bomb_files_limit_exceeded"):
                inspect_learning_backup(archive, max_files=1)

    def test_anti_downgrade_and_audited_override(self) -> None:
        base_ts = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
        with Scratch() as tmp:
            root = Path(tmp)
            src = root / "src"
            _populate_learning_root(src, catalog_epoch=2)
            archive = root / "old.tar.gz"
            create_learning_backup(archive, learning_root=src, catalog_epoch=2, backup_epoch=2, created_at=base_ts)

            dst = root / "dst"
            dst.mkdir()

            # 1) Newer catalog_epoch blocked.
            (dst / BACKUP_STATE_FILE).write_text(
                json.dumps({"catalog_epoch": 5, "backup_epoch": 1, "created_at": base_ts.isoformat()}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(DowngradeBlockedError, "downgrade_blocked"):
                restore_learning_backup(archive, target_root=dst, validation_snapshots_dir=None)

            # 2) Newer backup_epoch blocked.
            (dst / BACKUP_STATE_FILE).write_text(
                json.dumps({"catalog_epoch": 2, "backup_epoch": 9, "created_at": base_ts.isoformat()}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(DowngradeBlockedError, "downgrade_blocked"):
                restore_learning_backup(archive, target_root=dst, validation_snapshots_dir=None)

            # 3) Equal epochs, newer created_at blocked.
            (dst / BACKUP_STATE_FILE).write_text(
                json.dumps(
                    {
                        "catalog_epoch": 2,
                        "backup_epoch": 2,
                        "created_at": (base_ts + timedelta(hours=1)).isoformat(),
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(DowngradeBlockedError, "downgrade_blocked"):
                restore_learning_backup(archive, target_root=dst, validation_snapshots_dir=None)

            # Missing reason rejected.
            with self.assertRaisesRegex(ValueError, "downgrade_reason_required"):
                RestorePolicy(dry_run=False, allow_downgrade=True, downgrade_reason="  ")

            # Explicit override succeeds and writes restore-audit.jsonl.
            res = restore_learning_backup(
                archive,
                target_root=dst,
                validation_snapshots_dir=None,
                policy=RestorePolicy(dry_run=False, allow_downgrade=True, downgrade_reason="rollback bad run"),
            )
            self.assertTrue(res["downgrade_overridden"])
            audit_lines = (dst / RESTORE_AUDIT_FILE).read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(audit_lines), 1)
            entry = json.loads(audit_lines[0])
            self.assertTrue(entry["downgrade_overridden"])
            self.assertEqual(entry["reason"], "rollback bad run")

    def test_exact_unlearning_union_and_cohort_guard_and_rollback(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            src = root / "src"
            _populate_learning_root(src, catalog_epoch=3, revoked=["fam_arch_revoked"])
            archive = root / "bundle.tar.gz"
            create_learning_backup(archive, profile="full-learning", learning_root=src, backup_epoch=2)

            # Cohort guard blocks restore if validation snapshot shares family_id.
            val_dir = root / "val_snaps"
            save_snapshot(
                val_dir,
                {
                    "schema": "reference-snapshot/1",
                    "snapshot_id": "VAL-1",
                    "source_sha": "c" * 64,
                    "family_id": "fam_dev_1",
                    "cohort": "validation",
                    "status": "silver",
                    "provenance": {
                        "generator": "local-ocr/1",
                        "model": "tesseract-best",
                        "reviewer": None,
                        "human_verified": False,
                        "discrepancies": [],
                    },
                    "pages": [{"page": 1, "width_mpt": 595000.0, "height_mpt": 842000.0, "rotation": 0, "blocks": []}],
                },
                compressed=True,
                subdir="common",
                update_manifest=True,
            )
            dst_leak = root / "dst_leak"
            with self.assertRaisesRegex(ValueError, "validation_family_leak"):
                restore_learning_backup(
                    archive,
                    target_root=dst_leak,
                    validation_snapshots_dir=val_dir,
                    policy=RestorePolicy(dry_run=False),
                )

            # Target has a different revoked family; union preserves both!
            dst = root / "dst"
            _populate_learning_root(dst, catalog_epoch=1, revoked=["fam_target_revoked"])
            (dst / "ws-dev/models/critic/v1/weights.bin").write_bytes(b"OLD-TARGET-WEIGHTS")

            # Fault injection mid-swap MUST roll back target intact.
            def _boom(rel: str) -> None:
                if rel == "dev-bundle":
                    raise RuntimeError("injected_swap_failure")

            with self.assertRaisesRegex(RuntimeError, "injected_swap_failure"):
                restore_learning_backup(
                    archive,
                    target_root=dst,
                    validation_snapshots_dir=None,
                    policy=RestorePolicy(dry_run=False, create_rollback=True),
                    _swap_hook=_boom,
                )
            self.assertEqual((dst / "ws-dev/models/critic/v1/weights.bin").read_bytes(), b"OLD-TARGET-WEIGHTS")

            # Normal restore merges revoked_families in backup-state, ws-dev/state.json, and journal.jsonl.
            res = restore_learning_backup(
                archive,
                target_root=dst,
                validation_snapshots_dir=None,
                policy=RestorePolicy(dry_run=False, create_rollback=True),
            )
            expected = ["fam_arch_revoked", "fam_target_revoked"]
            self.assertEqual(res["revoked_families"], expected)
            self.assertEqual(json.loads((dst / BACKUP_STATE_FILE).read_text())["revoked_families"], expected)
            self.assertEqual(json.loads((dst / "ws-dev/state.json").read_text())["revoked_families"], expected)
            j_fams = {
                ev.get("family")
                for ev in FileJournal(dst / "dev-bundle/journal.jsonl").verify()
                if ev.get("kind") == "grant.revoked"
            }
            self.assertEqual(j_fams, set(expected))

            # CLI round-trip smoke check.
            cli_archive = root / "cli.tar.gz"
            rc_c = learning_cli.main(
                [
                    "backup",
                    "create",
                    "--out",
                    str(cli_archive),
                    "--profile",
                    "weights-only",
                    "--learning-root",
                    str(src),
                ]
            )
            rc_i = learning_cli.main(["backup", "inspect", str(cli_archive)])
            rc_r = learning_cli.main(
                [
                    "backup",
                    "restore",
                    str(cli_archive),
                    "--target-root",
                    str(root / "cli_dst"),
                    "--validation-snapshots",
                    str(root / "empty_val"),
                    "--dry-run",
                ]
            )
            self.assertEqual((rc_c, rc_i, rc_r), (0, 0, 0))


if __name__ == "__main__":
    unittest.main()
