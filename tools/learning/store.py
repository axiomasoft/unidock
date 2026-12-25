"""Private, immutable artifacts published via `ops.scratch.Scratch` and atomic rename."""

import errno
import os
import re
import shutil
from pathlib import Path

from adapters.wire import encode, require, sha
from ops.scratch import Scratch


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
    """Stage inside local `tmp/` via `Scratch()`, verify, and atomically publish into `parent/name`."""
    dest = parent / component(name)
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    require(
        parent.resolve() == parent and not dest.is_symlink() and files,
        "unsafe artifact root",
    )
    with Scratch() as tmp:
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
            try:
                stage.rename(dest)
                sync(parent)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                sibling = parent / f".{dest.name}.{os.getpid()}.stage"
                if sibling.exists():
                    shutil.rmtree(sibling)
                try:
                    sibling.mkdir(mode=0o700)
                    for key, data in files.items():
                        with (sibling / component(key)).open("xb") as f:
                            f.write(data)
                            f.flush()
                            os.fchmod(f.fileno(), 0o400)
                            os.fsync(f.fileno())
                    sync(sibling)
                    sibling.rename(dest)
                    sync(parent)
                finally:
                    if sibling.exists():
                        shutil.rmtree(sibling)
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
