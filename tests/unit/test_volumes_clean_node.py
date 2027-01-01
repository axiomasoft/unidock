"""Offline unit tests for clean-node backups (manifest v2 image archives, TASK-0014 / AUD-0021)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from ops import volume_images, volumes
from ops.scratch import Scratch

WITNESS_OK = {
    "authority": "aaa  /store/denials\nbbb  /store/identity\n",
    "journal": "aaa  /store/denials\nccc  /store/space\nddd  /store/opens\n",
}
APP_ID = "sha256:" + ("1" * 64)
DB_ID = "sha256:" + ("2" * 64)
APP_REF = volumes.IMAGES[0]
DB_REF = volumes.IMAGES[1]
REF_TO_ID = {APP_REF: APP_ID, DB_REF: DB_ID}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_v2_backup(base: Path, *, payloads: dict[str, bytes] | None = None) -> Path:
    bk = base / "backup-v2"
    bk.mkdir(mode=0o700, parents=True)
    images_dir = bk / "images"
    images_dir.mkdir(mode=0o700)
    data_map = payloads or {
        APP_REF: b"tar-image-app-payload",
        DB_REF: b"tar-image-db-payload",
    }
    sums: dict[str, str] = {}
    for name in volumes.OWNERS:
        tar_path = bk / f"{name}.tar"
        tar_path.write_bytes(f"vol:{name}".encode())
        sums[name] = volumes.digest(tar_path)

    image_archives: list[dict[str, object]] = []
    used: set[str] = set()
    for ref, img_id in ((APP_REF, APP_ID), (DB_REF, DB_ID)):
        rel = volume_images.make_archive_relpath(ref, img_id, used=used)
        archive = bk / rel
        blob = data_map[ref]
        archive.write_bytes(blob)
        image_archives.append(
            {
                "image_ref": ref,
                "image_id": img_id,
                "archive": rel,
                "sha256": _sha256_bytes(blob),
                "size_bytes": len(blob),
            }
        )

    manifest = {
        "version": 2,
        "source": "dead-source",
        "images": [APP_ID, DB_ID],
        "image_archives": image_archives,
        "sums": sums,
        "witness": WITNESS_OK,
        "witness_sha256": volumes._canonical_sha256(WITNESS_OK),
    }
    (bk / "manifest.json").write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    return bk


def _make_v1_backup(base: Path, *, include_version: bool) -> Path:
    bk = base / "backup-v1"
    bk.mkdir(mode=0o700, parents=True)
    sums: dict[str, str] = {}
    for name in volumes.OWNERS:
        tar_path = bk / f"{name}.tar"
        tar_path.write_bytes(f"vol:{name}".encode())
        sums[name] = volumes.digest(tar_path)
    manifest: dict[str, object] = {
        "source": "dead-source",
        "images": [APP_ID, DB_ID],
        "sums": sums,
        "witness": WITNESS_OK,
        "witness_sha256": volumes._canonical_sha256(WITNESS_OK),
    }
    if include_version:
        manifest["version"] = 1
    (bk / "manifest.json").write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    return bk


class CleanNodeVolumesTests(unittest.TestCase):
    def test_save_manifest_v2_exports_image_archives_with_metadata(self) -> None:
        docker_calls: list[tuple[object, ...]] = []
        event_order: list[str] = []

        def fake_compose(_project, *args, **kwargs):
            if args and args[0] == "stop":
                event_order.append("stop")
            return subprocess.CompletedProcess([], 0, stdout=b"cid123\n", stderr=b"")

        def fake_docker(*args, **kwargs):
            docker_calls.append(args)
            if args[:2] == ("inspect", "-f"):
                img_id = APP_ID if len([c for c in docker_calls if c[:2] == ("inspect", "-f")]) == 1 else DB_ID
                return subprocess.CompletedProcess([], 0, stdout=(img_id + "\n").encode(), stderr=b"")
            if args[0] == "save":
                event_order.append(f"save:{args[3]}")
                out_path = Path(str(args[2]))
                out_path.write_bytes(f"saved-image:{args[3]}".encode())
                return subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
            raise AssertionError(f"unexpected docker call: {args}")

        def fake_utility(_project, name, exe, *args, stdout=None, **kwargs):
            if exe == "tar" and stdout is not None:
                stdout.write(f"tar:{name}".encode())
            return subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")

        with Scratch() as tmp:
            bk = Path(tmp) / "bk-v2"
            with (
                patch.object(volumes, "compose", side_effect=fake_compose),
                patch.object(volumes, "images", return_value=[APP_ID, DB_ID]),
                patch.object(volumes, "docker", side_effect=fake_docker),
                patch.object(volumes, "utility", side_effect=fake_utility),
                patch.object(volumes, "_volume_witness", return_value=WITNESS_OK),
            ):
                volumes.save("src-proj", bk)

            manifest = json.loads((bk / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], 2)
            self.assertEqual(manifest["images"], [APP_ID, DB_ID])
            self.assertEqual(manifest["witness"], WITNESS_OK)
            self.assertEqual(manifest["witness_sha256"], volumes._canonical_sha256(WITNESS_OK))
            self.assertEqual(len(manifest["image_archives"]), 2)
            # Images are exported before stopping containers so downtime does not increase.
            self.assertLess(event_order.index(f"save:{APP_REF}"), event_order.index("stop"))
            self.assertLess(event_order.index(f"save:{DB_REF}"), event_order.index("stop"))
            for entry, (ref, img_id) in zip(manifest["image_archives"], REF_TO_ID.items(), strict=True):
                self.assertEqual(entry["image_ref"], ref)
                self.assertEqual(entry["image_id"], img_id)
                self.assertRegex(entry["archive"], r"^images/[a-z0-9][a-z0-9_-]*\.tar$")
                archive = bk / entry["archive"]
                self.assertTrue(archive.is_file())
                self.assertEqual(entry["size_bytes"], archive.stat().st_size)
                self.assertEqual(entry["sha256"], volumes.digest(archive))

    def test_save_rejects_tag_change_after_image_export(self) -> None:
        ids = [APP_ID, DB_ID]
        with (
            Scratch() as tmp,
            patch.object(volumes, "compose"),
            patch.object(volumes, "images", side_effect=[ids, [APP_ID, APP_ID]]),
            patch.object(volumes, "docker", side_effect=[subprocess.CompletedProcess([], 0, i.encode()) for i in ids]),
            patch.object(volumes, "save_images") as export,
            self.assertRaisesRegex(ValueError, "image tag changed"),
        ):
            volumes.save("src-race", Path(tmp) / "backup")
        export.assert_called_once()

    def _assert_manifest_rejected(self, bk: Path, manifest: object, error: str) -> None:
        (bk / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with (
            patch.object(volumes, "fresh"),
            patch.object(volumes, "docker") as docker,
            self.assertRaisesRegex(ValueError, error),
        ):
            volumes.restore("clean-invalid", bk, standalone=True)
        docker.assert_not_called()

    def test_restore_rejects_invalid_archive_metadata_before_docker_load(self) -> None:
        other_ref = "unidock/database:other" if volumes.IMAGE_TAG != "other" else "unidock/database:current"
        with Scratch() as tmp:
            bk = _make_v2_backup(Path(tmp))
            original = (bk / "manifest.json").read_text(encoding="utf-8")
            for field, value, error in (
                ("size_bytes", 0, "image archive size mismatch"),
                ("image_id", "sha256:" + "3" * 64, "do not match images list"),
                ("image_ref", other_ref, "image_ref.*FS_IMAGE_TAG"),
                ("image_id", APP_ID, "duplicate image_id"),
                ("image_ref", APP_REF, "duplicate image_ref"),
            ):
                with self.subTest(field=field, value=value):
                    manifest = json.loads(original)
                    manifest["image_archives"][1][field] = value
                    self._assert_manifest_rejected(bk, manifest, error)

    def test_restore_requires_manifest_object_and_v2_archive_list(self) -> None:
        with Scratch() as tmp:
            bk = _make_v2_backup(Path(tmp))
            manifest = json.loads((bk / "manifest.json").read_text(encoding="utf-8"))
            del manifest["image_archives"]
            self._assert_manifest_rejected(bk, manifest, "missing image_archives")
            manifest["image_archives"] = {}
            self._assert_manifest_rejected(bk, manifest, "image_archives must be a list")
            self._assert_manifest_rejected(bk, [], "backup manifest must be an object")

    def test_save_no_images_writes_v1_manifest(self) -> None:
        def fake_compose(_project, *args, **kwargs):
            return subprocess.CompletedProcess([], 0, stdout=b"cid1\n", stderr=b"")

        def fake_utility(_project, name, exe, *args, stdout=None, **kwargs):
            if exe == "tar" and stdout is not None:
                stdout.write(f"tar:{name}".encode())
            return subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")

        with Scratch() as tmp:
            bk = Path(tmp) / "bk-v1"
            with (
                patch.object(volumes, "compose", side_effect=fake_compose),
                patch.object(volumes, "images", return_value=[APP_ID, DB_ID]),
                patch.object(
                    volumes,
                    "docker",
                    side_effect=[
                        subprocess.CompletedProcess([], 0, stdout=(APP_ID + "\n").encode()),
                        subprocess.CompletedProcess([], 0, stdout=(DB_ID + "\n").encode()),
                    ],
                ),
                patch.object(volumes, "utility", side_effect=fake_utility),
                patch.object(volumes, "_volume_witness", return_value=WITNESS_OK),
            ):
                volumes.save("src-v1", bk, include_images=False)

            manifest = json.loads((bk / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], 1)
            self.assertNotIn("image_archives", manifest)
            self.assertFalse((bk / "images").exists())

    def test_restore_checks_all_tags_before_loading_any_image(self) -> None:
        missing = subprocess.CompletedProcess([], 0, stdout=b"")
        conflict = subprocess.CompletedProcess([], 0, stdout=APP_ID.encode())
        error = subprocess.CalledProcessError(1, ["docker"], stderr=b"permission denied")
        for result, exception in ((conflict, ValueError), (error, subprocess.CalledProcessError)):
            with (
                self.subTest(result=result),
                Scratch() as tmp,
                patch.object(volumes, "fresh"),
                patch.object(volumes, "docker", side_effect=[missing, result]) as docker,
                self.assertRaises(exception),
            ):
                volumes.restore("clean-conflict", _make_v2_backup(Path(tmp)), standalone=True)
            self.assertEqual([call.args[-1] for call in docker.call_args_list], [APP_REF, DB_REF])
            self.assertFalse(any(call.args[0] == "load" for call in docker.call_args_list))

    def test_restore_clean_node_verifies_loads_and_rechecks_image_id(self) -> None:
        local_store: dict[str, str] = {}
        loaded_paths: list[Path] = []
        compose_calls: list[tuple[object, ...]] = []

        def fake_docker(*args, **kwargs):
            if args[:4] == ("image", "ls", "--quiet", "--no-trunc"):
                ref = str(args[4])
                if ref not in local_store:
                    return subprocess.CompletedProcess([], 0, stdout=b"")
                return subprocess.CompletedProcess([], 0, stdout=(local_store[ref] + "\n").encode(), stderr=b"")
            if args[:2] == ("load", "-i"):
                archive = Path(str(args[2]))
                loaded_paths.append(archive)
                if "application" in archive.name:
                    local_store[APP_REF] = APP_ID
                elif "database" in archive.name:
                    local_store[DB_REF] = DB_ID
                return subprocess.CompletedProcess([], 0, stdout=b"Loaded image\n", stderr=b"")
            raise AssertionError(f"unexpected docker call: {args}")

        def fake_images() -> list[str]:
            if APP_REF not in local_store or DB_REF not in local_store:
                raise subprocess.CalledProcessError(1, ["docker", "image", "inspect"])
            return [local_store[APP_REF], local_store[DB_REF]]

        def fake_compose(project, *args, **kwargs):
            self.assertNotEqual(project, "dead-source")
            compose_calls.append(args)
            return subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")

        with Scratch() as tmp:
            bk = _make_v2_backup(Path(tmp))
            with (
                patch.object(volumes, "fresh"),
                patch.object(volumes, "docker", side_effect=fake_docker),
                patch.object(volumes, "images", side_effect=fake_images),
                patch.object(volumes, "compose", side_effect=fake_compose),
                patch.object(volumes, "utility"),
                patch.object(volumes, "_volume_witness", return_value=WITNESS_OK),
            ):
                volumes.restore("clean-node-1", bk, standalone=True)

            self.assertEqual(len(loaded_paths), 2)
            self.assertTrue(any(args[-1] == "ready" for args in compose_calls))

            # Second restore when images are already present locally must not call docker load.
            loaded_paths.clear()
            with (
                patch.object(volumes, "fresh"),
                patch.object(volumes, "docker", side_effect=fake_docker),
                patch.object(volumes, "images", side_effect=fake_images),
                patch.object(volumes, "compose", side_effect=fake_compose),
                patch.object(volumes, "utility"),
                patch.object(volumes, "_volume_witness", return_value=WITNESS_OK),
            ):
                volumes.restore("clean-node-2", bk, standalone=True)
            self.assertEqual(loaded_paths, [])

    def test_restore_rejects_tampered_image_archive_before_docker_load(self) -> None:
        with Scratch() as tmp:
            bk = _make_v2_backup(Path(tmp))
            manifest = json.loads((bk / "manifest.json").read_text(encoding="utf-8"))
            first_archive = bk / manifest["image_archives"][0]["archive"]
            raw = bytearray(first_archive.read_bytes())
            raw[0] ^= 0xFF  # Same file size, flipped byte.
            first_archive.write_bytes(bytes(raw))

            with (
                patch.object(volumes, "fresh"),
                patch.object(volumes, "docker") as mock_docker,
                patch.object(volumes, "compose") as mock_compose,
                self.assertRaisesRegex(ValueError, "checksum mismatch"),
            ):
                volumes.restore("clean-tampered", bk, standalone=True)
            mock_docker.assert_not_called()
            mock_compose.assert_not_called()

    def test_restore_rejects_post_load_image_id_mismatch(self) -> None:
        wrong_id = "sha256:" + ("9" * 64)
        local_store: dict[str, str] = {}

        def fake_docker(*args, **kwargs):
            if args[:4] == ("image", "ls", "--quiet", "--no-trunc"):
                ref = str(args[4])
                if ref not in local_store:
                    return subprocess.CompletedProcess([], 0, stdout=b"")
                return subprocess.CompletedProcess([], 0, stdout=(local_store[ref] + "\n").encode(), stderr=b"")
            if args[:2] == ("load", "-i"):
                local_store[APP_REF] = wrong_id
                return subprocess.CompletedProcess([], 0, stdout=b"Loaded wrong\n", stderr=b"")
            raise AssertionError(f"unexpected docker call: {args}")

        with Scratch() as tmp:
            bk = _make_v2_backup(Path(tmp))
            with (
                patch.object(volumes, "fresh"),
                patch.object(volumes, "docker", side_effect=fake_docker),
                patch.object(volumes, "images", return_value=[wrong_id, DB_ID]),
                patch.object(volumes, "compose") as mock_compose,
                self.assertRaisesRegex(ValueError, "loaded image id mismatch"),
            ):
                volumes.restore("clean-bad-id", bk, standalone=True)
            mock_compose.assert_not_called()

    def test_restore_rejects_path_traversal_and_symlinks(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            outside = root / "outside.tar"
            outside.write_bytes(b"evil")

            for bad_rel in (
                "../outside.tar",
                "images/../outside.tar",
                str(outside),
                "images/nested/app.tar",
                "images/.hidden.tar",
            ):
                bk = _make_v2_backup(root / f"case-{hashlib.sha256(bad_rel.encode()).hexdigest()[:8]}")
                manifest = json.loads((bk / "manifest.json").read_text(encoding="utf-8"))
                manifest["image_archives"][0]["archive"] = bad_rel
                manifest["image_archives"][0]["sha256"] = _sha256_bytes(b"evil")
                manifest["image_archives"][0]["size_bytes"] = len(b"evil")
                (bk / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                with (
                    patch.object(volumes, "fresh"),
                    patch.object(volumes, "docker") as mock_docker,
                    self.assertRaisesRegex(ValueError, "unsafe image archive path"),
                ):
                    volumes.restore("proj-trav", bk, standalone=True)
                mock_docker.assert_not_called()

            # Duplicate archive path rejected.
            bk_dup = _make_v2_backup(root / "case-dup")
            m_dup = json.loads((bk_dup / "manifest.json").read_text(encoding="utf-8"))
            m_dup["image_archives"][1]["archive"] = m_dup["image_archives"][0]["archive"]
            m_dup["image_archives"][1]["sha256"] = m_dup["image_archives"][0]["sha256"]
            m_dup["image_archives"][1]["size_bytes"] = m_dup["image_archives"][0]["size_bytes"]
            (bk_dup / "manifest.json").write_text(json.dumps(m_dup), encoding="utf-8")
            with (
                patch.object(volumes, "fresh"),
                patch.object(volumes, "docker") as mock_docker,
                self.assertRaisesRegex(ValueError, "duplicate image archive path"),
            ):
                volumes.restore("proj-dup", bk_dup, standalone=True)
            mock_docker.assert_not_called()

            # Symlink archive file rejected before docker load.
            bk_sym = _make_v2_backup(root / "case-sym-file")
            m_sym = json.loads((bk_sym / "manifest.json").read_text(encoding="utf-8"))
            target_file = bk_sym / m_sym["image_archives"][0]["archive"]
            target_file.unlink()
            target_file.symlink_to(outside)
            m_sym["image_archives"][0]["sha256"] = _sha256_bytes(b"evil")
            m_sym["image_archives"][0]["size_bytes"] = len(b"evil")
            (bk_sym / "manifest.json").write_text(json.dumps(m_sym), encoding="utf-8")
            with (
                patch.object(volumes, "fresh"),
                patch.object(volumes, "docker") as mock_docker,
                self.assertRaisesRegex(ValueError, "symlink image archive forbidden"),
            ):
                volumes.restore("proj-sym-file", bk_sym, standalone=True)
            mock_docker.assert_not_called()

            # Symlink images/ directory rejected before docker load.
            bk_dir_sym = _make_v2_backup(root / "case-sym-dir")
            real_images = root / "real-images"
            (bk_dir_sym / "images").rename(real_images)
            (bk_dir_sym / "images").symlink_to(real_images)
            with (
                patch.object(volumes, "fresh"),
                patch.object(volumes, "docker") as mock_docker,
                self.assertRaisesRegex(ValueError, "symlink image archive directory forbidden"),
            ):
                volumes.restore("proj-sym-dir", bk_dir_sym, standalone=True)
            mock_docker.assert_not_called()

    def test_v1_manifest_backward_compatibility_and_invalid_versions(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            for idx, inc_ver in enumerate((False, True)):
                bk = _make_v1_backup(root / f"v1-{idx}", include_version=inc_ver)
                with (
                    patch.object(volumes, "fresh"),
                    patch.object(volumes, "images", return_value=[APP_ID, DB_ID]),
                    patch.object(volumes, "docker") as mock_docker,
                    patch.object(volumes, "compose", return_value=subprocess.CompletedProcess([], 0, b"", b"")),
                    patch.object(volumes, "utility"),
                    patch.object(volumes, "_volume_witness", return_value=WITNESS_OK),
                ):
                    volumes.restore(f"proj-v1-{idx}", bk, standalone=True)
                mock_docker.assert_not_called()

                # Mismatched local images still rejected for v1.
                with (
                    patch.object(volumes, "fresh"),
                    patch.object(volumes, "images", return_value=[APP_ID, "sha256:" + ("f" * 64)]),
                    self.assertRaisesRegex(ValueError, "restore requires the saved images"),
                ):
                    volumes.restore(f"proj-v1-bad-{idx}", bk, standalone=True)

            # Unsupported version fails closed.
            with self.assertRaisesRegex(ValueError, "unsupported backup manifest version"):
                volume_images.manifest_version({"version": 99})
            with self.assertRaisesRegex(ValueError, "image_archives requires version 2"):
                volume_images.manifest_version({"version": 1, "image_archives": []})

    def test_v2_restore_still_rejects_stale_revocation_witness(self) -> None:
        stale_witness = {**WITNESS_OK, "journal": "stale  /store/denials\nccc  /store/space\nddd  /store/opens\n"}
        with Scratch() as tmp:
            root = Path(tmp)
            bk = _make_v2_backup(root)
            local_store = {APP_REF: APP_ID, DB_REF: DB_ID}

            def fake_docker(*args, **kwargs):
                if args[:4] == ("image", "ls", "--quiet", "--no-trunc"):
                    ref = str(args[4])
                    return subprocess.CompletedProcess([], 0, stdout=(local_store[ref] + "\n").encode(), stderr=b"")
                raise AssertionError(f"unexpected docker call: {args}")

            with (
                patch.object(volumes, "fresh"),
                patch.object(volumes, "docker", side_effect=fake_docker),
                patch.object(volumes, "images", return_value=[APP_ID, DB_ID]),
                patch.object(volumes, "compose", return_value=subprocess.CompletedProcess([], 0, b"", b"")),
                patch.object(volumes, "utility"),
                patch.object(volumes, "_volume_witness", return_value=stale_witness),
                self.assertRaisesRegex(ValueError, "stale backup"),
            ):
                volumes.restore("proj-stale", bk, standalone=True)

            wf = root / "witness.json"
            wf.write_text(
                json.dumps({"witness": stale_witness, "witness_sha256": volumes._canonical_sha256(stale_witness)}),
                encoding="utf-8",
            )
            with (
                patch.object(volumes, "fresh"),
                patch.object(volumes, "docker", side_effect=fake_docker),
                patch.object(volumes, "images", return_value=[APP_ID, DB_ID]),
                patch.object(volumes, "compose", return_value=subprocess.CompletedProcess([], 0, b"", b"")),
                patch.object(volumes, "utility"),
                patch.object(volumes, "_volume_witness", return_value=WITNESS_OK),
                self.assertRaisesRegex(ValueError, "stale backup"),
            ):
                volumes.restore("proj-stale-wf", bk, standalone=True, witness_file=wf)


if __name__ == "__main__":
    unittest.main()
