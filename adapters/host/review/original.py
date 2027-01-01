"""Read and render only the bytes identified by the reference snapshot."""

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from adapters.common.review_revision import RevisionConflict
from ops.scratch import Scratch


def verify_original(path: Path, source_sha: str, output: BinaryIO | None = None) -> None:
    digest = hashlib.sha256()
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise RevisionConflict("review_source_changed")
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                if output is not None:
                    output.write(chunk)
    finally:
        os.close(parent)
    if digest.hexdigest() != source_sha:
        raise RevisionConflict("review_source_changed")


@contextmanager
def verified_copy(path: Path, source_sha: str) -> Iterator[Path]:
    # Path-based readers must never reopen a replaceable original after hashing.
    with Scratch() as tmp:
        target = Path(tmp) / path.name
        with target.open("xb") as out:
            verify_original(path, source_sha, out)
        yield target
