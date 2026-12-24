#!/usr/bin/env python3
"""Cold, local copy. Always restore to an unused Compose project."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
OWNERS = {"data": "999:999", "journal": "33:33", "originals": "33:33", "authority": "34:33"}
IMAGE_TAG = os.environ.get("FS_IMAGE_TAG", "current")
if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", IMAGE_TAG):
    raise ValueError("invalid FS_IMAGE_TAG")
IMAGES = [f"fasynthes/{name}:{IMAGE_TAG}" for name in ("application", "database")]


def docker(*args, **kwargs):
    return subprocess.run(["docker", *args], check=True, **kwargs)


def compose(project, *args, **kwargs):
    if not re.fullmatch("[a-z0-9][a-z0-9_-]*", project):
        raise ValueError("project")
    return docker("compose", "-p", project, "-f", ROOT / "deploy/compose.yaml", *args, **kwargs)


def fresh(project):
    if (any(v.startswith(project + "_") for v in docker("volume", "ls", "-q", text=True, capture_output=True).stdout.splitlines())
            or compose(project, "ps", "-aq", capture_output=True).stdout):
        raise ValueError("destination already exists")


def utility(project, name, executable, *args, write=False, **kwargs):
    volume = project + "_" + name
    docker("volume", "inspect", volume, stdout=subprocess.DEVNULL)
    return docker("run", "--rm", "-i", "--network", "none", "--pull=never", "--read-only",
                  "--cap-drop=ALL", "--user", OWNERS[name], "-v", f"{volume}:/store:{'rw' if write else 'ro'}",
                  "--entrypoint", executable, IMAGES[1], *args, **kwargs)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def images():
    return docker("image", "inspect", "--format", "{{.Id}}", *IMAGES, capture_output=True).stdout.decode().splitlines()


def save(project, path):
    path.mkdir(mode=0o700)
    compose(project, "exec", "-T", "app", "/fasynthes", "ready")
    ids = images()
    for service, image in zip(["app", "db"], ids):
        cid = compose(project, "ps", "-q", service, capture_output=True).stdout.decode().strip()
        if docker("inspect", "-f", "{{.Image}}", cid, capture_output=True).stdout.decode().strip() != image:
            raise ValueError("image tag changed")
    try:
        compose(project, "stop", "app", "policy", "db")
        sums = {}
        for name in OWNERS:
            archive = path / (name + ".tar")
            with archive.open("xb") as stream:
                utility(project, name, "tar", "-C", "/store", "-cf", "-", ".", stdout=stream)
            sums[name] = digest(archive)
        (path / "manifest.json").write_text(json.dumps(dict(source=project, images=ids, sums=sums)))
    finally:
        compose(project, "up", "-d", "--wait", "--wait-timeout", "50")


def restore(project, path):
    fresh(project)
    manifest = json.loads((path / "manifest.json").read_text())
    if images() != manifest["images"]:
        raise ValueError("restore requires the saved images")
    for name in OWNERS:
        if digest(path / (name + ".tar")) != manifest["sums"][name]:
            raise ValueError("backup checksum")
    # Require the independent authority from the original installation.
    # A consistent but entirely old set of volumes is insufficient.
    source = manifest["source"]
    compose(source, "exec", "-T", "app", "/fasynthes", "ready")
    compose(project, "create")
    for name in OWNERS:
        with (path / (name + ".tar")).open("rb") as stream:
            utility(project, name, "tar", "-C", "/store", "--keep-old-files", "--no-same-owner",
                    "-xpf", "-", write=True, stdin=stream)
    for name in ["authority", "journal"]:
        keys = ["denials", "identity"] if name == "authority" else ["denials", "space", "opens"]
        def witness(p):
            return utility(p, name, "sha256sum", *["/store/" + k for k in keys], capture_output=True).stdout
        if witness(source) != witness(project):
            raise ValueError("stale backup")
    compose(project, "up", "-d", "--wait", "policy", "db")
    compose(project, "run", "--rm", "--no-deps", "init", "verify-store")
    compose(project, "up", "-d", "--wait", "--wait-timeout", "50")


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["save", "restore"])
    parser.add_argument("project")
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    (save if args.action == "save" else restore)(args.project, args.directory)
