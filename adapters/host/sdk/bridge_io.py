"""File, cursor-checkpoint, and NDJSON streaming helpers for `adapters.host.sdk.bridge`."""

from __future__ import annotations

import contextlib
import json
import os
import stat
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.wire import encode

from .consumers import ResultConsumer
from .errors import SchemaError


def read_regular_file(path: Path, *, max_bytes: int, label: str) -> bytes:
    if path.is_symlink():
        raise SchemaError(f"{label}_symlink_forbidden", code="BadSchema")
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise SchemaError(f"{label}_unreadable:{exc.strerror}", code="BadSchema") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SchemaError(f"{label}_not_regular_file", code="BadSchema")
        if st.st_size > max_bytes:
            raise SchemaError(f"{label}_too_large", code="Limit")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read(max_bytes + 1)
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise SchemaError(f"{label}_too_large", code="Limit")
    return data


def read_stdin_bytes(*, max_bytes: int, label: str) -> bytes:
    data = sys.stdin.buffer.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise SchemaError(f"{label}_too_large", code="Limit")
    return data


def read_json_input(raw: str | None, *, max_bytes: int = 1 << 20) -> dict[str, Any]:
    if raw is not None:
        if len(raw.encode("utf-8")) > max_bytes:
            raise SchemaError("payload_too_large", code="Limit")
        parsed = json.loads(raw)
    else:
        text = sys.stdin.read(max_bytes + 1)
        if len(text.encode("utf-8")) > max_bytes:
            raise SchemaError("stdin_payload_too_large", code="Limit")
        parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise SchemaError("payload_must_be_object", code="BadSchema")
    return parsed


def atomic_write_json(target: Path, payload: Mapping[str, Any], *, scratch_dir: Path | None = None) -> None:
    """Atomically write JSON without touching system `/tmp` (uses target parent or `scratch_dir`)."""
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    stage_dir = scratch_dir if (scratch_dir is not None and scratch_dir.is_dir()) else parent
    same_fs = stage_dir.stat().st_dev == parent.stat().st_dev
    tmp_dir = stage_dir if same_fs else parent
    fd, tmp_name = tempfile.mkstemp(prefix=".cursor-", dir=str(tmp_dir))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(encode(dict(payload)))
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, target)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


class BridgeStreamConsumer(ResultConsumer):
    """Result consumer supporting atomic cursor checkpointing and optional NDJSON streaming."""

    def __init__(
        self,
        *,
        cursor_file: Path | None = None,
        scratch_dir: Path | None = None,
        ndjson: bool = False,
        collect: bool = True,
    ) -> None:
        self.cursor_file = cursor_file
        self.scratch_dir = scratch_dir
        self.ndjson = ndjson
        self.collect = collect
        self.parts: list[dict[str, Any]] = []
        self._seen_parts: set[tuple[str, int]] = set()
        self.items: list[dict[str, Any]] = []
        self.gaps: list[dict[str, Any]] = []
        self._page_part: dict[str, Any] | None = None
        self._page_items: list[dict[str, Any]] = []
        self._page_gaps: list[dict[str, Any]] = []

    def _emit_ndjson(self, record: dict[str, Any]) -> None:
        sys.stdout.buffer.write(encode(record) + b"\n")
        sys.stdout.buffer.flush()

    def load_cursor(self, receipt: Mapping[str, Any]) -> dict[str, Any] | None:
        del receipt
        if self.cursor_file is None or not self.cursor_file.exists():
            return None
        raw = read_regular_file(self.cursor_file, max_bytes=65_536, label="cursor")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise SchemaError("invalid_cursor_file", code="BadSchema")
        if data.get("complete") is True:
            return None
        cursor = data.get("after")
        return dict(cursor) if isinstance(cursor, dict) else None

    def on_part(self, receipt: Mapping[str, Any], part: Mapping[str, Any]) -> None:
        del receipt
        p_dict = dict(part)
        self._page_part = p_dict
        self._page_items = []
        self._page_gaps = []
        key = (str(p_dict.get("id", "")), int(p_dict.get("ordinal", 0)))
        if self.collect and key not in self._seen_parts:
            self._seen_parts.add(key)
            self.parts.append(p_dict)

    def on_item(self, receipt: Mapping[str, Any], part: Mapping[str, Any], item: Mapping[str, Any]) -> None:
        del receipt, part
        i_dict = dict(item)
        if self.ndjson:
            self._page_items.append(i_dict)
        if self.collect:
            self.items.append(i_dict)

    def on_gap(self, receipt: Mapping[str, Any], part: Mapping[str, Any], reason: str) -> None:
        del receipt
        g_dict = {"part": dict(part), "reason": reason}
        if self.ndjson:
            self._page_gaps.append(g_dict)
        if self.collect:
            self.gaps.append(g_dict)

    def save_cursor(self, receipt: Mapping[str, Any], cursor: Mapping[str, Any] | None) -> None:
        del receipt
        if self.ndjson and self._page_part is not None:
            self._emit_ndjson(
                {
                    "type": "page",
                    "part": self._page_part,
                    "items": self._page_items,
                    "gaps": self._page_gaps,
                    "next": dict(cursor) if cursor is not None else None,
                }
            )
            self._page_part = None
            self._page_items = []
            self._page_gaps = []
        if self.cursor_file is not None:
            payload: dict[str, Any] = (
                {"complete": True, "after": None} if cursor is None else {"complete": False, "after": dict(cursor)}
            )
            atomic_write_json(self.cursor_file, payload, scratch_dir=self.scratch_dir)

    def on_complete(self, receipt: Mapping[str, Any], summary: Mapping[str, Any]) -> None:
        del receipt
        if self.ndjson:
            self._emit_ndjson({"type": "summary", "status": "ok", "summary": dict(summary)})
