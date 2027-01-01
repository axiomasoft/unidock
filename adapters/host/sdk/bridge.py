"""Read-only stdio/CLI D18 bridge over AF_UNIX for non-Python hosts (zero secrets, zero DB)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.wire import encode

from .bridge_io import BridgeStreamConsumer, read_json_input, read_regular_file, read_stdin_bytes
from .client import HostClient
from .errors import HostClientError, PolicyDeniedError, SchemaError
from .policy import AllowlistPolicyHook
from .unix_transport import MAX_INGEST_BYTES, UnixSocketTransport

_VALID_MODES = frozenset({"strict_allowlist", "host_direct_and_allowlist", "host_validated_origins"})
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


def _scratch_dir_from_env() -> Path | None:
    raw = os.environ.get("FS_BRIDGE_SCRATCH_DIR", "").strip()
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_dir() and not p.is_symlink() else None


def _poll_kwargs(req: Mapping[str, Any]) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"limit": int(req.get("limit", 128))}
    for key in ("poll_attempts", "poll_interval_s", "pending_timeout_s", "read_retries", "read_retry_backoff_s"):
        if req.get(key) is not None:
            kwargs[key] = req[key]
    return kwargs


def _handle_ingest_file(client: HostClient, args: argparse.Namespace) -> dict[str, Any]:
    if args.stdin:
        data = read_stdin_bytes(max_bytes=MAX_INGEST_BYTES, label="ingest_stdin")
    elif args.file:
        data = read_regular_file(Path(args.file), max_bytes=MAX_INGEST_BYTES, label="ingest_file")
    else:
        raise SchemaError("ingest_file_or_stdin_required", code="BadSchema")
    if args.origin_json is not None:
        origin = json.loads(args.origin_json)
        if not isinstance(origin, list):
            raise SchemaError("origin_json_must_be_list", code="BadSchema")
        manifest, payload = client.builder.build_archive_entry(
            data,
            object_key=args.object_key,
            occurrence=args.occurrence,
            origin=origin,
            version_key=args.version_key,
            version_no=int(args.version_no),
            acl=args.acl,
            delivery_key=args.delivery_key,
        )
    else:
        if args.occurrence != "direct":
            raise SchemaError("non_direct_occurrence_requires_origin_json", code="BadSchema")
        manifest, payload = client.builder.build_direct(
            data,
            object_key=args.object_key,
            version_key=args.version_key,
            version_no=int(args.version_no),
            acl=args.acl,
            delivery_key=args.delivery_key,
        )
    receipt = client.safe_ingest(manifest, payload) if args.auto_recover else client.ingest(manifest, payload)
    return {"status": "ok", "data": receipt}


def _handle_read_all(client: HostClient, args: argparse.Namespace, req: Mapping[str, Any]) -> dict[str, Any] | None:
    cursor_file = Path(args.cursor_file) if args.cursor_file else None
    consumer = BridgeStreamConsumer(
        cursor_file=cursor_file,
        scratch_dir=_scratch_dir_from_env(),
        ndjson=bool(args.ndjson),
        collect=not bool(args.ndjson),
    )
    summary = client.read_all(req["receipt"], consumer, **_poll_kwargs(req))
    if args.ndjson:
        return None
    return {
        "status": "ok",
        "data": {"summary": summary, "parts": consumer.parts, "items": consumer.items, "gaps": consumer.gaps},
    }


def _handle_read_domain(client: HostClient, req: Mapping[str, Any]) -> dict[str, Any]:
    from adapters.extensions import snapshot_to_domain_document

    consumer = BridgeStreamConsumer(collect=True)
    summary = client.read_all(req["receipt"], consumer, **_poll_kwargs(req))
    doc_id = str(req.get("doc_id") or summary.get("rev") or "doc")
    doc = snapshot_to_domain_document(
        doc_id,
        consumer.parts,
        consumer.items,
        family_id=str(req.get("family_id") or "unknown"),
        cohort=str(req.get("cohort") or "unknown"),
        source_sha=req.get("source_sha"),
        include_hidden=bool(req.get("include_hidden", True)),
    )
    return {
        "status": "ok",
        "data": {"summary": summary, "document": doc.to_dict(), "gaps": consumer.gaps},
    }


def _dispatch(client: HostClient, transport: UnixSocketTransport, args: argparse.Namespace) -> dict[str, Any] | None:
    cmd = args.command
    if cmd == "health":
        return {"status": "ok", "data": transport.health_check()}
    if cmd == "capabilities":
        return {"status": "ok", "data": client.capabilities()}
    if cmd == "ingest-file":
        return _handle_ingest_file(client, args)
    if cmd in ("ingest", "status", "recover"):
        manifest = json.loads(
            read_regular_file(Path(args.manifest), max_bytes=_MAX_MANIFEST_BYTES, label="manifest").decode("utf-8")
        )
        if cmd == "ingest":
            data = read_regular_file(Path(args.file), max_bytes=MAX_INGEST_BYTES, label="ingest_file")
            return {"status": "ok", "data": client.ingest(manifest, data)}
        if cmd == "status":
            return {"status": "ok", "data": client.status(manifest)}
        recovered = client.recover_receipt(manifest)
        return {"status": "ok", "data": recovered if recovered is not None else {"state": "absent"}}
    req = read_json_input(args.payload)
    if cmd == "read-page":
        page_data = client.read_page(req["receipt"], after=req.get("after"), limit=int(req.get("limit", 128)))
        return {"status": "ok", "data": page_data}
    if cmd == "read-address":
        return {"status": "ok", "data": client.read_address(req["receipt"], req["address"])}
    if cmd == "read-domain":
        return _handle_read_domain(client, req)
    return _handle_read_all(client, args, req)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only D18 Unix-socket bridge for non-Python hosts.")
    parser.add_argument("--socket", default=os.environ.get("FS_SOCKET_PATH", "/ipc/library.sock"))
    parser.add_argument("--source", default=os.environ.get("FS_SOURCE", "host"))
    parser.add_argument("--timeout-s", type=float, default=float(os.environ.get("FS_BRIDGE_TIMEOUT_S", "30")))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("health")
    sub.add_parser("capabilities")
    for name in ("ingest", "status", "recover"):
        p = sub.add_parser(name)
        p.add_argument("--manifest", required=True)
        if name == "ingest":
            p.add_argument("--file", required=True)
    p_inf = sub.add_parser("ingest-file")
    p_inf.add_argument("--file", default=None)
    p_inf.add_argument("--stdin", action="store_true")
    p_inf.add_argument("--object-key", required=True)
    p_inf.add_argument("--version-key", default=None)
    p_inf.add_argument("--version-no", type=int, default=1)
    p_inf.add_argument("--acl", default="acl")
    p_inf.add_argument("--delivery-key", default=None)
    p_inf.add_argument("--occurrence", default="direct")
    p_inf.add_argument("--origin-json", default=None)
    p_inf.add_argument("--auto-recover", action="store_true")
    for name in ("read-page", "read-all", "read-address", "read-domain"):
        p = sub.add_parser(name)
        p.add_argument("--payload", default=None, help="JSON string; reads stdin if omitted.")
        if name == "read-all":
            p.add_argument("--ndjson", action="store_true")
            p.add_argument("--cursor-file", default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        policy = _load_policy_from_env()
        transport = UnixSocketTransport(args.socket, source=args.source, timeout_s=args.timeout_s)
        client = HostClient(transport, policy=policy)
        result = _dispatch(client, transport, args)
    except HostClientError as exc:
        err = {"status": "error", "error": exc.code, "retry": exc.retry, "detail": str(exc)}
        sys.stdout.buffer.write(encode(err) + b"\n")
        return 2
    except (OSError, TimeoutError, ConnectionError) as exc:
        err = {"status": "error", "error": "Unavailable", "retry": "lookup", "detail": str(exc)}
        sys.stdout.buffer.write(encode(err) + b"\n")
        return 2
    except (json.JSONDecodeError, ValueError, KeyError) as exc:
        err = {"status": "error", "error": "BadSchema", "retry": "none", "detail": str(exc)}
        sys.stdout.buffer.write(encode(err) + b"\n")
        return 2
    if result is not None:
        sys.stdout.buffer.write(encode(result) + b"\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
