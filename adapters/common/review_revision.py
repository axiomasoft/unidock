"""Compare the displayed archive revision under the lock shared by Review writers."""

from __future__ import annotations

import fcntl
import gzip
import hashlib
import io
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_MAX_GZ_BYTES = 128 * 1024 * 1024


class RevisionRequired(ValueError):
    """The client did not identify the version it inspected."""


class RevisionConflict(ValueError):
    """The supplied tag no longer identifies the stored snapshot."""


@contextmanager
def archive_writer(root: Path) -> Iterator[None]:
    # Separate Review processes also share SHA256SUMS. Lock the stable directory,
    # as a successful write replaces both the snapshot and the manifest inodes.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def read_revision(path: Path) -> tuple[dict[str, Any], str]:
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError("missing_snapshot")
    compressed = path.read_bytes()
    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
        raw = stream.read(_MAX_GZ_BYTES + 1)
    if len(raw) > _MAX_GZ_BYTES:
        raise ValueError("oversize_snapshot")
    snap = json.loads(raw.decode("utf-8"))
    if path.name != f"{snap['snapshot_id']}.snapshot.json.gz":
        raise ValueError("snapshot_id_mismatch")
    return snap, f'"{hashlib.sha256(compressed).hexdigest()}"'


def require_revision(expected: str | None, current: str) -> None:
    if expected is None:
        raise RevisionRequired("review_revision_required")
    if expected != current:
        raise RevisionConflict("review_revision_changed")


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.lstat().st_mode & 0o644
    except FileNotFoundError:
        mode = 0o600
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
