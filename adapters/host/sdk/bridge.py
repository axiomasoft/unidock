"""Read-only stdio/CLI D18 bridge over AF_UNIX for non-Python hosts (zero secrets, zero DB)."""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.wire import encode

from .client import HostClient
from .consumers import CollectingResultConsumer
from .errors import HostClientError, PolicyDeniedError, SchemaError
from .policy import AllowlistPolicyHook
from .unix_transport import MAX_INGEST_BYTES, UnixSocketTransport

_VALID_MODES = frozenset({"strict_allowlist", "host_direct_and_allowlist", "host_validated_origins"})
_MAX_STDIN_JSON_BYTES = 1 << 20
_MAX_MANIFEST_BYTES = 1 << 20


def _is_valid_id(value: str) -> bool:
    return (1 <= len(value) <= 160) and all(ch.isascii() and (ch.isalnum() or ch in "_-") for ch in value)


def _valid_origin(occurrence: str, origin: Sequence[Mapping[str, Any]]) -> bool:
    if occurrence == "direct" or not _is_valid_id(occurrence) or not (1 <= len(origin) <= 32):
        return False
    seen: set[tuple[str, str, str]] = set()
    for step in origin:
        keys = (str(step.get("kind", "")), str(step.get("id", "")), str(step.get("version", "")))
        inv = str(step.get("inventory", ""))
        ordinal = step.get("ordinal")
        if not all(_is_valid_id(k) for k in (*keys, inv)) or not isinstance(ordinal, int) or ordinal < 0:
            return False
        if keys in seen:
            return False
        seen.add(keys)
    return True


class BridgePolicyHook(AllowlistPolicyHook):
    """Fail-closed policy hook matching Rust `FS_POLICY_MODE` / `FS_ALLOWED_ACLS` semantics."""

    def __init__(
        self,
        *,
        mode: str = "strict_allowlist",
        allowed_acls: Sequence[str] = ("acl",),
        allowed_paths: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    ) -> None:
        if mode not in _VALID_MODES:
            raise ValueError(f"invalid_policy_mode:{mode}")
        if not allowed_acls:
            raise ValueError("empty_allowed_acls")
        for pat in allowed_acls:
            prefix = pat[:-1] if pat.endswith("*") else pat
            if pat == "*" or "*" in prefix or not _is_valid_id(prefix):
                raise ValueError(f"invalid_allowed_acl:{pat}")
        super().__init__(
            allowed_acls=allowed_acls,
            allow_direct=mode != "strict_allowlist",
            allowed_paths=allowed_paths,
        )
        self.mode = mode
        self._acl_patterns = tuple(allowed_acls)

    def _acl_allowed(self, acl: str) -> bool:
        return any(acl.startswith(pat[:-1]) if pat.endswith("*") else acl == pat for pat in self._acl_patterns)

    def before_ingest(self, manifest: Mapping[str, Any]) -> None:
        acl = str(manifest.get("acl", ""))
        if not self._acl_allowed(acl):
            raise PolicyDeniedError(f"acl_not_allowed:{acl}", code="Denied")
        occ = str(manifest.get("external", {}).get("occurrence", ""))
        origin = manifest.get("origin", [])
        if occ == "direct":
            if self.mode == "strict_allowlist" or origin:
                raise PolicyDeniedError("direct_ingest_denied", code="Denied")
            return
        if self.mode == "host_validated_origins":
            if not _valid_origin(occ, origin):
                raise PolicyDeniedError(f"invalid_origin:{occ}", code="Denied")
            return
        expected = self.allowed_paths.get(occ)
        if expected is None or expected != origin:
            raise PolicyDeniedError(f"occurrence_path_denied:{occ}", code="Denied")


def _load_policy_from_env() -> BridgePolicyHook:
    mode = os.environ.get("FS_POLICY_MODE", "strict_allowlist").strip()
    acls = json.loads(os.environ.get("FS_ALLOWED_ACLS", '["acl"]'))
    raw_paths = json.loads(os.environ.get("FS_ALLOWED_PATHS", "[]"))
    if isinstance(raw_paths, list):
        paths = {str(item["occurrence"]): item["origin"] for item in raw_paths}
    elif isinstance(raw_paths, dict):
        paths = raw_paths
    else:
        raise ValueError("invalid_allowed_paths")
    return BridgePolicyHook(mode=mode, allowed_acls=acls, allowed_paths=paths)


def _read_regular_file(path: Path, *, max_bytes: int, label: str) -> bytes:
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


def _read_json_input(raw: str | None) -> dict[str, Any]:
    if raw is not None:
        if len(raw.encode("utf-8")) > _MAX_STDIN_JSON_BYTES:
            raise SchemaError("payload_too_large", code="Limit")
        parsed = json.loads(raw)
    else:
        text = sys.stdin.read(_MAX_STDIN_JSON_BYTES + 1)
        if len(text.encode("utf-8")) > _MAX_STDIN_JSON_BYTES:
            raise SchemaError("stdin_payload_too_large", code="Limit")
        parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise SchemaError("payload_must_be_object", code="BadSchema")
    return parsed


def _dispatch(client: HostClient, args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "ingest":
        manifest = json.loads(
            _read_regular_file(Path(args.manifest), max_bytes=_MAX_MANIFEST_BYTES, label="manifest").decode("utf-8")
        )
        data = _read_regular_file(Path(args.file), max_bytes=MAX_INGEST_BYTES, label="ingest_file")
        return {"status": "ok", "data": client.ingest(manifest, data)}
    if args.command == "status":
        manifest = json.loads(
            _read_regular_file(Path(args.manifest), max_bytes=_MAX_MANIFEST_BYTES, label="manifest").decode("utf-8")
        )
        return {"status": "ok", "data": client.status(manifest)}
    req = _read_json_input(args.payload)
    if args.command == "read-page":
        page_data = client.read_page(req["receipt"], after=req.get("after"), limit=int(req.get("limit", 128)))
        return {"status": "ok", "data": page_data}
    if args.command == "read-address":
        return {"status": "ok", "data": client.read_address(req["receipt"], req["address"])}
    consumer = CollectingResultConsumer()
    poll_kwargs: dict[str, Any] = {"limit": int(req.get("limit", 128))}
    for key in ("poll_attempts", "poll_interval_s", "pending_timeout_s"):
        if req.get(key) is not None:
            poll_kwargs[key] = req[key]
    summary = client.read_all(req["receipt"], consumer, **poll_kwargs)
    return {
        "status": "ok",
        "data": {"summary": summary, "parts": consumer.parts, "items": consumer.items, "gaps": consumer.gaps},
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only D18 Unix-socket bridge for non-Python hosts.")
    parser.add_argument("--socket", default=os.environ.get("FS_SOCKET_PATH", "/ipc/library.sock"))
    parser.add_argument("--source", default=os.environ.get("FS_SOURCE", "host"))
    parser.add_argument("--timeout-s", type=float, default=float(os.environ.get("FS_BRIDGE_TIMEOUT_S", "30")))
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("ingest", "status"):
        p = sub.add_parser(name)
        p.add_argument("--manifest", required=True)
        if name == "ingest":
            p.add_argument("--file", required=True)
    for name in ("read-page", "read-all", "read-address"):
        p = sub.add_parser(name)
        p.add_argument("--payload", default=None, help="JSON string; reads stdin if omitted.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        policy = _load_policy_from_env()
        transport = UnixSocketTransport(args.socket, source=args.source, timeout_s=args.timeout_s)
        client = HostClient(transport, policy=policy)
        result = _dispatch(client, args)
    except HostClientError as exc:
        err = {"status": "error", "error": exc.code, "retry": exc.retry, "detail": str(exc)}
        sys.stdout.buffer.write(encode(err) + b"\n")
        return 2
    except Exception as exc:
        err = {"status": "error", "error": "BadSchema", "retry": "none", "detail": str(exc)}
        sys.stdout.buffer.write(encode(err) + b"\n")
        return 2
    sys.stdout.buffer.write(encode(result) + b"\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
