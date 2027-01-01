"""Compare the displayed archive revision under the lock shared by Review writers."""

from __future__ import annotations

import fcntl
import gzip
import hashlib
import io
import json
import os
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
