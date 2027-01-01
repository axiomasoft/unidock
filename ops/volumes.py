#!/usr/bin/env python3
"""Cold, local copy and restore. Always restore to an unused Compose project."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from ops.volume_images import (
    MANIFEST_VERSION_V1,
    MANIFEST_VERSION_V2,
    VerifiedImageArchive,
    ensure_images_for_restore,
    manifest_version,
    save_images,
    verify_image_archives,
)

ROOT = Path(__file__).resolve().parents[1]
OWNERS = {"data": "999:999", "journal": "33:33", "originals": "33:33", "authority": "34:33"}
WITNESS_KEYS = {
    "authority": ("denials", "identity"),
    "journal": ("denials", "space", "opens"),
}
IMAGE_TAG = os.environ.get("FS_IMAGE_TAG", "current")
if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", IMAGE_TAG):
    raise ValueError("invalid FS_IMAGE_TAG")
IMAGES = [f"unidock/{name}:{IMAGE_TAG}" for name in ("application", "database")]


def docker(*args, **kwargs):
    docker_bin = shutil.which("docker")
    if docker_bin is None:
        raise FileNotFoundError("docker executable not found on PATH")
    return subprocess.run([docker_bin, *args], check=True, **kwargs)  # noqa: S603


def compose_cmd(
    project: str,
    *args: object,
    overlays: Sequence[Path | str] = (),
    env_file: Path | str | None = None,
    base_file: Path | str | None = None,
) -> list[str]:
    if not re.fullmatch("[a-z0-9][a-z0-9_-]*", project):
        raise ValueError("project")
    cmd = ["docker", "compose", "-p", project]
    if env_file is not None:
        cmd.extend(["--env-file", str(env_file)])
    cmd.extend(["-f", str(base_file if base_file is not None else ROOT / "deploy/compose.yaml")])
    for overlay in overlays:
        cmd.extend(["-f", str(overlay)])
    cmd.extend(str(a) for a in args)
    return cmd


def compose(
    project: str,
    *args: object,
    overlays: Sequence[Path | str] = (),
    env_file: Path | str | None = None,
    **kwargs,
):
    cmd = compose_cmd(project, *args, overlays=overlays, env_file=env_file)
    return docker(*cmd[1:], **kwargs)


def fresh(
    project: str,
    *,
    overlays: Sequence[Path | str] = (),
    env_file: Path | str | None = None,
) -> None:
    vols = docker("volume", "ls", "-q", text=True, capture_output=True).stdout.splitlines()
    if (
        any(v.startswith(project + "_") for v in vols)
        or compose(project, "ps", "-aq", overlays=overlays, env_file=env_file, capture_output=True).stdout
    ):
        raise ValueError("destination already exists")


def utility(project: str, name: str, executable: str, *args: str, write: bool = False, **kwargs):
    volume = project + "_" + name
    docker("volume", "inspect", volume, stdout=subprocess.DEVNULL)
    return docker(
        "run",
        "--rm",
        "-i",
        "--network",
        "none",
        "--pull=never",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--pids-limit=32",
        "--memory=256m",
        "--user",
        OWNERS[name],
        "-v",
        f"{volume}:/store:{'rw' if write else 'ro'}",
        "--entrypoint",
        executable,
        IMAGES[1],
        *args,
        **kwargs,
    )


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _canonical_sha256(obj: object) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _volume_witness(project: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for name, keys in WITNESS_KEYS.items():
        res = utility(project, name, "sha256sum", *["/store/" + k for k in keys], capture_output=True)
        out[name] = res.stdout.decode("utf-8")
    return out


def _extract_denials_sha(sha256sum_output: str) -> str | None:
    for line in sha256sum_output.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].endswith("/denials"):
            return parts[0]
    return None


def _verify_standalone_witness(
    project: str,
    manifest: dict,
    witness_file: Path | None,
    *,
    allow_missing_witness: bool = False,
) -> None:
    actual = _volume_witness(project)
    if witness_file is not None:
        raw = json.loads(witness_file.read_text(encoding="utf-8"))
        expected = raw.get("witness", raw)
        if "witness_sha256" in raw and _canonical_sha256(expected) != raw["witness_sha256"]:
            raise ValueError("witness file checksum mismatch")
        if actual != expected:
            raise ValueError("stale backup")
        return
    if "witness" in manifest:
        expected = manifest["witness"]
        if "witness_sha256" in manifest and _canonical_sha256(expected) != manifest["witness_sha256"]:
            raise ValueError("manifest witness checksum mismatch")
        if actual != expected:
            raise ValueError("stale backup")
        return
    if not allow_missing_witness:
        raise ValueError("missing_witness_verification")
    auth_denials = _extract_denials_sha(actual["authority"])
    jour_denials = _extract_denials_sha(actual["journal"])
    if not auth_denials or auth_denials != jour_denials:
        raise ValueError("stale backup")


def images() -> list[str]:
    return docker("image", "inspect", "--format", "{{.Id}}", *IMAGES, capture_output=True).stdout.decode().splitlines()


def save(
    project: str,
    path: Path,
    *,
    overlays: Sequence[Path | str] = (),
    env_file: Path | str | None = None,
    include_images: bool = True,
) -> None:
    path.mkdir(mode=0o700)
    compose(project, "exec", "-T", "app", "/unidock", "ready", overlays=overlays, env_file=env_file)
    ids = images()
    for service, image in zip(["app", "db"], ids, strict=False):
        cid = (
            compose(project, "ps", "-q", service, overlays=overlays, env_file=env_file, capture_output=True)
            .stdout.decode()
            .strip()
        )
        if docker("inspect", "-f", "{{.Image}}", cid, capture_output=True).stdout.decode().strip() != image:
            raise ValueError("image tag changed")
    image_archives: list[dict[str, object]] | None = None
    if include_images:
        image_archives = save_images(path, IMAGES, ids, docker_fn=docker, digest_fn=digest)
        if images() != ids:
            raise ValueError("image tag changed")
    try:
        compose(project, "stop", "app", "policy", "db", overlays=overlays, env_file=env_file)
        sums = {}
        for name in OWNERS:
            archive = path / (name + ".tar")
            with archive.open("xb") as stream:
                utility(project, name, "tar", "-C", "/store", "-cf", "-", ".", stdout=stream)
            sums[name] = digest(archive)
        witness = _volume_witness(project)
        manifest: dict[str, object] = {
            "version": MANIFEST_VERSION_V2 if include_images else MANIFEST_VERSION_V1,
            "source": project,
            "images": ids,
            "sums": sums,
            "witness": witness,
            "witness_sha256": _canonical_sha256(witness),
        }
        if image_archives is not None:
            manifest["image_archives"] = image_archives
        (path / "manifest.json").write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    finally:
        compose(project, "up", "-d", "--wait", "--wait-timeout", "50", overlays=overlays, env_file=env_file)


def restore(
    project: str,
    path: Path,
    *,
    overlays: Sequence[Path | str] = (),
    env_file: Path | str | None = None,
    standalone: bool = False,
    witness_file: Path | None = None,
    allow_missing_witness: bool = False,
) -> None:
    fresh(project, overlays=overlays, env_file=env_file)
    manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("backup manifest must be an object")
    version = manifest_version(manifest)
    verified_archives: list[VerifiedImageArchive] | None = None
    if version == MANIFEST_VERSION_V2:
        # Verify all archive paths, symlinks, sizes, and SHA-256 before any docker load.
        verified_archives = verify_image_archives(path, manifest, digest_fn=digest)
    elif images() != manifest["images"]:
        raise ValueError("restore requires the saved images")
    for name in OWNERS:
        if digest(path / (name + ".tar")) != manifest["sums"][name]:
            raise ValueError("backup checksum")
    if version == MANIFEST_VERSION_V2:
        ensure_images_for_restore(
            path,
            manifest,
            docker_fn=docker,
            digest_fn=digest,
            inspect_images_fn=images,
            expected_refs=IMAGES,
            verified_archives=verified_archives,
        )
    if not standalone:
        # Require the independent authority from the original installation.
        source = manifest["source"]
        compose(source, "exec", "-T", "app", "/unidock", "ready", overlays=overlays, env_file=env_file)
    compose(project, "create", overlays=overlays, env_file=env_file)
    for name in OWNERS:
        with (path / (name + ".tar")).open("rb") as stream:
            utility(
                project,
                name,
                "tar",
                "-C",
                "/store",
                "--keep-old-files",
                "--no-same-owner",
                "-xpf",
                "-",
                write=True,
                stdin=stream,
            )
    if standalone:
        _verify_standalone_witness(
            project,
            manifest,
            witness_file,
            allow_missing_witness=allow_missing_witness,
        )
    else:
        if _volume_witness(manifest["source"]) != _volume_witness(project):
            raise ValueError("stale backup")
    compose(project, "up", "-d", "--wait", "policy", "db", overlays=overlays, env_file=env_file)
    compose(project, "run", "--rm", "--no-deps", "init", "verify-store", overlays=overlays, env_file=env_file)
    compose(project, "up", "-d", "--wait", "--wait-timeout", "50", overlays=overlays, env_file=env_file)
    if standalone:
        compose(project, "exec", "-T", "app", "/unidock", "ready", overlays=overlays, env_file=env_file)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["save", "restore"])
    parser.add_argument("project")
    parser.add_argument("directory", type=Path)
    parser.add_argument("--overlay", action="append", default=[], type=Path, help="Compose overlay file (repeatable).")
    parser.add_argument("--env-file", default=None, type=Path, help="Compose env file.")
    parser.add_argument("--standalone", action="store_true", help="Cold restore without live source project.")
    parser.add_argument(
        "--witness-file", default=None, type=Path, help="Out-of-band witness JSON for standalone restore."
    )
    parser.add_argument(
        "--allow-missing-witness",
        action="store_true",
        help="Explicitly allow standalone restore without external/manifest witness verification.",
    )
    parser.add_argument(
        "--no-images",
        action="store_true",
        help="Write a legacy v1 manifest without saving Docker image archives (save only).",
    )
    args = parser.parse_args()
    if args.action == "save":
        if args.standalone or args.witness_file is not None or args.allow_missing_witness:
            parser.error("--standalone/--witness-file/--allow-missing-witness are valid only with restore")
        save(
            args.project,
            args.directory,
            overlays=args.overlay,
            env_file=args.env_file,
            include_images=not args.no_images,
        )
    else:
        if args.no_images:
            parser.error("--no-images is valid only with save")
        restore(
            args.project,
            args.directory,
            overlays=args.overlay,
            env_file=args.env_file,
            standalone=args.standalone,
            witness_file=args.witness_file,
            allow_missing_witness=args.allow_missing_witness,
        )
