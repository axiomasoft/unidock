"""Shared atomic I/O, SHA-256 hashing, and numerically stable math helpers for tools/learning."""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

__all__ = [
    "atomic_write_bytes",
    "atomic_write_json",
    "clamp01",
    "sha256_bytes",
    "sha256_file",
    "sigmoid",
]


def atomic_write_bytes(path: Path, raw: bytes, *, dir_mode: int = 0o700) -> Path:
    """Atomically write bytes via sibling temp file + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=dir_mode)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise
    return target


def atomic_write_json(path: Path, data: Mapping[str, Any], *, dir_mode: int = 0o700) -> Path:
    """Serialize a mapping deterministically (sorted keys, UTF-8) and write atomically."""
    raw = (json.dumps(dict(data), ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    return atomic_write_bytes(path, raw, dir_mode=dir_mode)


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest of bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    """Stream-hash a file on disk in 1 MiB chunks."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sigmoid(z: float) -> float:
    """Numerically stable logistic sigmoid clamped to [-35, 35]."""
    if z >= 35.0:
        return 1.0
    if z <= -35.0:
        return 0.0
    return 1.0 / (1.0 + math.exp(-z))


def clamp01(x: float) -> float:
    """Clamp finite float into [0.0, 1.0]."""
    return max(0.0, min(1.0, float(x)))
