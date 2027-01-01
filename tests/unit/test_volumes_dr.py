"""Offline unit tests for ops.volumes overlay/env-file/standalone restore and ops.dr_check cold recovery."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from ops import dr_check, volumes
from ops.scratch import Scratch


class VolumesAndColdDrTests(unittest.TestCase):
    def test_compose_cmd_forwards_env_file_and_overlays(self) -> None:
        cmd = volumes.compose_cmd(
            "proj_1",
            "up",
            "-d",
            overlays=[Path("/tmp/a.yaml"), Path("/tmp/b.yaml")],  # noqa: S108  # path-forwarding literal
            env_file=Path("/tmp/host.env"),  # noqa: S108  # path-forwarding literal
        )
        self.assertEqual(
            cmd,
            [
                "docker",
                "compose",
                "-p",
                "proj_1",
                "--env-file",
                "/tmp/host.env",  # noqa: S108  # path-forwarding literal
                "-f",
                str(volumes.ROOT / "deploy/compose.yaml"),
                "-f",
                "/tmp/a.yaml",  # noqa: S108  # path-forwarding literal
                "-f",
                "/tmp/b.yaml",  # noqa: S108  # path-forwarding literal
                "up",
                "-d",
            ],
        )
        with self.assertRaises(ValueError):
            volumes.compose_cmd("BAD PROJECT!", "ps")

    def test_save_records_witness_and_forwards_overlays(self) -> None:
        compose_calls: list[tuple] = []
        witness_map = {
            "authority": "aaa  /store/denials\nbbb  /store/identity\n",
            "journal": "aaa  /store/denials\nccc  /store/space\nddd  /store/opens\n",
        }

        def fake_compose(project, *args, overlays=(), env_file=None, **kwargs):
            compose_calls.append((project, args, tuple(overlays), env_file))
            return subprocess.CompletedProcess([], 0, stdout=b"cid123\n", stderr=b"")

        def fake_utility(_project, name, exe, *args, stdout=None, **kwargs):
            if exe == "tar" and stdout is not None:
                stdout.write(f"tar:{name}".encode())
            return subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")

        with Scratch() as tmp:
            backup = Path(tmp) / "bk"
            with (
                patch.object(volumes, "compose", side_effect=fake_compose),
                patch.object(volumes, "images", return_value=["img_app", "img_db"]),
                patch.object(volumes, "utility", side_effect=fake_utility),
                patch.object(volumes, "_volume_witness", return_value=witness_map),
                # Force second docker inspect call to match img_db
                patch.object(
                    volumes,
                    "docker",
                    side_effect=[
                        subprocess.CompletedProcess([], 0, stdout=b"img_app\n"),
                        subprocess.CompletedProcess([], 0, stdout=b"img_db\n"),
                    ],
                ),
            ):
                volumes.save("src1", backup, overlays=["ov.yaml"], env_file="x.env", include_images=False)

            manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["source"], "src1")
            self.assertEqual(manifest["witness"], witness_map)
            self.assertEqual(manifest["witness_sha256"], volumes._canonical_sha256(witness_map))
            self.assertTrue(all(c[2] == ("ov.yaml",) and c[3] == "x.env" for c in compose_calls))

    def test_standalone_restore_never_contacts_source_and_checks_witness(self) -> None:
        compose_calls: list[tuple] = []
        witness_map = {
            "authority": "aaa  /store/denials\nbbb  /store/identity\n",
            "journal": "aaa  /store/denials\nccc  /store/space\nddd  /store/opens\n",
        }

        def _make_backup(base: Path) -> Path:
            bk = base / "backup"
            bk.mkdir(mode=0o700)
            sums = {}
            for name in volumes.OWNERS:
                p = bk / f"{name}.tar"
                p.write_bytes(f"data:{name}".encode())
                sums[name] = volumes.digest(p)
            manifest = {
                "source": "dead-source",
                "images": ["img_app", "img_db"],
                "sums": sums,
                "witness": witness_map,
                "witness_sha256": volumes._canonical_sha256(witness_map),
            }
            (bk / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            return bk

        def fake_compose(project, *args, overlays=(), env_file=None, **kwargs):
            self.assertNotEqual(project, "dead-source", "standalone restore must not require live source")
            compose_calls.append((project, args, tuple(overlays), env_file))
            return subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")

        with Scratch() as tmp:
            bk = _make_backup(Path(tmp))
            with (
                patch.object(volumes, "fresh"),
                patch.object(volumes, "images", return_value=["img_app", "img_db"]),
                patch.object(volumes, "compose", side_effect=fake_compose),
                patch.object(volumes, "utility"),
                patch.object(volumes, "_volume_witness", return_value=witness_map),
            ):
                volumes.restore("restored1", bk, overlays=["ov.yaml"], env_file="e.env", standalone=True)
            self.assertTrue(any(c[1][-1] == "ready" for c in compose_calls))

            # Tampered witness fails closed.
            bad_witness = {**witness_map, "journal": "tampered  /store/denials\n"}
            with (
                patch.object(volumes, "fresh"),
                patch.object(volumes, "images", return_value=["img_app", "img_db"]),
                patch.object(volumes, "compose", side_effect=fake_compose),
                patch.object(volumes, "utility"),
                patch.object(volumes, "_volume_witness", return_value=bad_witness),
                self.assertRaisesRegex(ValueError, "stale backup"),
            ):
                volumes.restore("restored2", bk, standalone=True)

            # Out-of-band witness_file mismatch fails closed.
            wf = Path(tmp) / "witness.json"
            wf.write_text(
                json.dumps({"witness": bad_witness, "witness_sha256": volumes._canonical_sha256(bad_witness)}),
                encoding="utf-8",
            )
            with (
                patch.object(volumes, "fresh"),
                patch.object(volumes, "images", return_value=["img_app", "img_db"]),
                patch.object(volumes, "compose", side_effect=fake_compose),
                patch.object(volumes, "utility"),
                patch.object(volumes, "_volume_witness", return_value=witness_map),
                self.assertRaisesRegex(ValueError, "stale backup"),
            ):
                volumes.restore("restored3", bk, standalone=True, witness_file=wf)

            # Corrupted tar fails closed.
            (bk / "journal.tar").write_bytes(b"corrupted")
            with (
                patch.object(volumes, "fresh"),
                patch.object(volumes, "images", return_value=["img_app", "img_db"]),
                self.assertRaisesRegex(ValueError, "backup checksum"),
            ):
                volumes.restore("restored4", bk, standalone=True)

    def test_dr_check_forwards_overlays_and_runs_cold_recovery(self) -> None:
        calls: list[tuple] = []

        def fake_compose(project, *args, overlays=(), env_file=None):
            calls.append((project, args, tuple(overlays), env_file))
            if "command -v pg_amcheck" in " ".join(args):
                return subprocess.CompletedProcess([], 0, stdout="/usr/bin/pg_amcheck\n", stderr="")
            if "verify-store" in args:
                return subprocess.CompletedProcess([], 0, stdout="true\n", stderr="")
            if "ready" in args:
                return subprocess.CompletedProcess([], 0, stdout='{"epoch":2}', stderr="")
            if "metrics" in args:
                return subprocess.CompletedProcess([], 0, stdout='{"schema":"observability/1"}', stderr="")
            return subprocess.CompletedProcess([], 0, stdout="ok", stderr="")

        def fake_psql(_project, sql, *, overlays=(), env_file=None):
            self.assertEqual(tuple(overlays), ("ov.yaml",))
            self.assertEqual(env_file, "host.env")
            return "on" if "data_checksums" in sql else "0"

        with Scratch() as tmp:
            rp = Path(tmp) / "dr.json"
            with (
                patch.object(dr_check, "restore") as mock_restore,
                patch.object(dr_check, "_compose", side_effect=fake_compose),
                patch.object(dr_check, "_psql", side_effect=fake_psql),
            ):
                report = dr_check.run_cold_recovery_dr_check(
                    Path(tmp) / "bk",
                    project="coldproj",
                    report_path=rp,
                    overlays=["ov.yaml"],
                    env_file="host.env",
                )
            mock_restore.assert_called_once()
            self.assertTrue(mock_restore.call_args.kwargs["standalone"])
            self.assertTrue(report["ok"])
            self.assertEqual(report["mode"], "cold_standalone_restore")
            self.assertTrue(any(c[1] == ("down", "-v") for c in calls))
            saved = json.loads(rp.read_text(encoding="utf-8"))
            self.assertEqual(saved["mode"], "cold_standalone_restore")


if __name__ == "__main__":
    unittest.main()
