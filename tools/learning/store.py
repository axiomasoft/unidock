"""Private, immutable artifacts. Publication by directory rename after full verification."""

import os
import re
import tempfile
from pathlib import Path

from adapters.wire import encode, require, sha


def component(name):
    require(
        isinstance(name, str)
        and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", name),
        "unsafe artifact key",
    )
    return name


def verified(path, digest):
    require(
        path.is_file() and not path.is_symlink() and sha(path.read_bytes()) == digest,
        "artifact integrity",
    )
    return path


def sync(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(parent, name, files, *, interrupt=False):
    """The root belongs to the trusted publisher. Readers only get selected read-only files."""
    dest = parent / component(name)
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    require(
        parent.resolve() == parent and not dest.is_symlink() and files,
        "unsafe artifact root",
    )
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        stage = Path(tmp) / "staged"
        stage.mkdir(mode=0o700)
        for key, data in files.items():
            with (stage / component(key)).open("xb") as f:
                f.write(data)
                f.flush()
                os.fchmod(f.fileno(), 0o400)
                os.fsync(f.fileno())
        sync(stage)
        if interrupt:
            raise InterruptedError("before publish")
        if not dest.exists():
            stage.rename(dest)
            sync(parent)
        require({f.name for f in dest.iterdir()} == files.keys(), "inventory conflict")
        for key, data in files.items():
            verified(dest / key, sha(data))
    return dest


def artifact(parent, meta, files, *, interrupt=False):
    manifest = dict(meta, files={k: sha(v) for k, v in files.items()})
    require("manifest.json" not in files, "reserved")
    raw = encode(manifest)
    return publish(
        parent, sha(raw), {**files, "manifest.json": raw}, interrupt=interrupt
    )
