"""Overridable host-agnostic client SDK for connecting any host app to fasynthes over D18."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Protocol

import jsonschema

from adapters.host.client import HOST, read as docker_host_read
from adapters.wire import encode

_ROOT = Path(__file__).resolve().parents[2]
_INGEST_VALIDATOR = jsonschema.Draft202012Validator(
    json.loads((_ROOT / "schemas/host/v1/host-ingest.json").read_bytes())
)
_RESPONSE_VALIDATOR = jsonschema.Draft202012Validator(
    json.loads((_ROOT / "schemas/host/v1/host-response.json").read_bytes())
)
_READ_VALIDATOR = jsonschema.Draft202012Validator(
    json.loads((_ROOT / "schemas/host/v1/host-read.json").read_bytes())
)
_ADDRESS_VALIDATOR = jsonschema.Draft202012Validator(
    json.loads((_ROOT / "schemas/v1/address.json").read_bytes())
)
_FEEDBACK_VALIDATOR = jsonschema.Draft202012Validator(
    json.loads((_ROOT / "schemas/host/v1/feedback.json").read_bytes())
)


class HostClientError(Exception):
    """Base typed error for D18 host client operations."""

    def __init__(self, message: str, *, code: str | None = None, retry: str = "none"):
        super().__init__(message)
        self.code = code or message
        self.retry = retry


class PolicyDeniedError(HostClientError):
    """Raised when a host PolicyHook narrows or rejects an action."""


class SchemaError(HostClientError):
    """Raised when a manifest, feedback payload, address, or wire reply violates its schema."""


class ReceiptConflictError(HostClientError):
    """Raised when a delivery_key is reused with conflicting bytes, SHA, or metadata."""


class SourceDeniedError(HostClientError):
    """Raised when fasynthes denies access to a document, path, or revoked revision."""


class AuthorityUnavailableError(HostClientError):
    """Raised when policy authority or the fasynthes service is unavailable or lagging."""


class TransportLostError(HostClientError):
    """Raised when the transport response is lost and status recovery is required."""


_ERROR_MAP: dict[str, type[HostClientError]] = {
    "BadSchema": SchemaError,
    "Denied": SourceDeniedError,
    "Conflict": ReceiptConflictError,
    "CursorConflict": ReceiptConflictError,
    "Unavailable": AuthorityUnavailableError,
    "offline": AuthorityUnavailableError,
}


def raise_for_wire_error(code: str, *, retry: str = "none", detail: str | None = None) -> None:
    cls = _ERROR_MAP.get(code, HostClientError)
    raise cls(detail or code, code=code, retry=retry)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_input_bytes(path_or_bytes: bytes | bytearray | Path | str) -> bytes:
    if isinstance(path_or_bytes, (bytes, bytearray)):
        return bytes(path_or_bytes)
    path = Path(path_or_bytes)
    if path.is_symlink() or not path.is_file():
        raise SchemaError(f"input must be a regular non-symlink file: {path}", code="BadSchema")
    return path.read_bytes()


def validate_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a D18 host-ingest/1 manifest strictly against schemas/host/v1/host-ingest.json."""
    obj = json.loads(encode(dict(manifest)))
    errors = list(_INGEST_VALIDATOR.iter_errors(obj))
    if errors:
        raise SchemaError(errors[0].message, code="BadSchema")
    return obj


def validate_feedback(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a feedback/amendment payload against schemas/host/v1/feedback.json."""
    obj = json.loads(encode(dict(payload)))
    errors = list(_FEEDBACK_VALIDATOR.iter_errors(obj))
    if errors:
        raise SchemaError(errors[0].message, code="BadSchema")
    return obj


def validate_address(address: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an observation address against schemas/v1/address.json."""
    obj = json.loads(encode(dict(address)))
    errors = list(_ADDRESS_VALIDATOR.iter_errors(obj))
    if errors:
        raise SchemaError(errors[0].message, code="BadSchema")
    return obj


class HostTransport(Protocol):
    """Transport boundary connecting HostClient to fasynthes (no SQL, no volume access)."""

    def ingest(self, manifest: dict[str, Any], data: bytes) -> dict[str, Any]: ...
    def status(self, manifest: dict[str, Any]) -> dict[str, Any]: ...
    def read(self, receipt: dict[str, Any], query: dict[str, Any]) -> dict[str, Any]: ...
    def feedback(self, receipt: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]: ...


class DockerClientTransport:
    """Default IPC transport invoking only the isolated fasynthes client container over Unix socket."""

    def __init__(
        self,
        *,
        project: str = "fasynthes-local",
        user: str = HOST,
        image: str = "fasynthes/application:current",
        compose_file: Path | str | None = None,
        timeout_s: float = 60.0,
        local_binding: str | None = None,
        host_binding: str | None = None,
    ) -> None:
        self.project = project
        self.user = user
        self.image = image
        self.compose_file = Path(compose_file) if compose_file else _ROOT / "deploy/compose.yaml"
        self.timeout_s = timeout_s
        self.local_binding = local_binding or os.environ.get("FS_LOCAL") or "11001:33:local"
        self.host_binding = host_binding or os.environ.get("FS_HOST") or "11002:33:host"

    def _run_container(self, op: str, input_dir: Path, file_name: str, manifest_name: str) -> dict[str, Any]:
        cmd = [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--pull=never",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user",
            self.user,
            "-e",
            f"FS_LOCAL={self.local_binding}",
            "-e",
            f"FS_HOST={self.host_binding}",
            "-v",
            f"{self.project}_ipc:/ipc:ro",
            "-v",
            f"{input_dir}:/input:ro",
            self.image,
            op,
            f"/input/{file_name}",
            f"@/input/{manifest_name}",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=self.timeout_s)
        except subprocess.TimeoutExpired as exc:
            raise TransportLostError("transport_timeout", code="Unavailable", retry="lookup") from exc
        if not proc.stdout:
            raise AuthorityUnavailableError(
                proc.stderr.decode("utf-8", errors="replace").strip() or "empty_reply",
                code="Unavailable",
                retry="lookup",
            )
        reply = json.loads(proc.stdout)
        _RESPONSE_VALIDATOR.validate(reply)
        if proc.returncode != 0 and reply.get("status") != "error":
            raise TransportLostError("transport_failed", code="Unavailable", retry="lookup")
        return reply

    def _stage_and_call(self, op: str, manifest: dict[str, Any], data: bytes | None) -> dict[str, Any]:
        from ops.scratch import Scratch

        with Scratch() as tmp:
            folder = Path(tmp)
            folder.chmod(0o755)
            manifest_path = folder / "manifest.json"
            manifest_path.write_bytes(encode(manifest))
            manifest_path.chmod(0o444)
            data_path = folder / "payload.bin"
            data_path.write_bytes(data if data is not None else b"")
            data_path.chmod(0o444)
            return self._run_container(op, folder, "payload.bin", "manifest.json")

    def ingest(self, manifest: dict[str, Any], data: bytes) -> dict[str, Any]:
        return self._stage_and_call("send", manifest, data)

    def status(self, manifest: dict[str, Any]) -> dict[str, Any]:
        return self._stage_and_call("status", manifest, None)

    def read(self, receipt: dict[str, Any], query: dict[str, Any]) -> dict[str, Any]:
        try:
            data = docker_host_read(self.user, receipt, query, project=self.project)
        except ValueError as exc:
            code = str(exc)
            if code == "source_denied":
                raise SourceDeniedError("Denied", code="Denied") from exc
            if code == "authority_unavailable":
                raise AuthorityUnavailableError("Unavailable", code="Unavailable") from exc
            raise
        return dict(v=1, id="read", epoch=1, retry="none", status="ok", error=None, data=data)

    def feedback(self, receipt: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        raise AuthorityUnavailableError(
            "feedback_transport_not_configured",
            code="Unavailable",
            retry="none",
        )


class IngestManifestBuilder:
    """Overridable builder producing validated D18 host-ingest/1 manifests."""

    def make_delivery_key(
        self,
        *,
        object_key: str,
        version_key: str,
        occurrence: str,
        sha: str,
        version_no: int,
    ) -> str:
        digest = hashlib.sha256(
            f"{object_key}:{version_key}:{occurrence}:{version_no}:{sha}".encode("utf-8")
        ).hexdigest()[:24]
        return f"dlv_{digest}"

    def make_acl(
        self,
        *,
        object_key: str,
        occurrence: str,
        origin: Sequence[Mapping[str, Any]],
        acl: str | None,
    ) -> str:
        return acl if acl is not None else "acl"

    def build_direct(
        self,
        path_or_bytes: bytes | bytearray | Path | str,
        *,
        object_key: str,
        version_key: str = "1",
        version_no: int = 1,
        delivery_key: str | None = None,
        acl: str | None = None,
        kind: str = "document",
    ) -> tuple[dict[str, Any], bytes]:
        data = _read_input_bytes(path_or_bytes)
        sha = _sha256_hex(data)
        resolved_acl = self.make_acl(object_key=object_key, occurrence="direct", origin=(), acl=acl)
        key = delivery_key or self.make_delivery_key(
            object_key=object_key,
            version_key=version_key,
            occurrence="direct",
            sha=sha,
            version_no=version_no,
        )
        manifest = validate_manifest(
            {
                "v": 1,
                "delivery_key": key,
                "external": {
                    "kind": kind,
                    "object_key": object_key,
                    "version_key": version_key,
                    "occurrence": "direct",
                },
                "version_no": version_no,
                "origin": [],
                "acl": resolved_acl,
                "bytes": len(data),
                "sha": sha,
            }
        )
        return manifest, data

    def build_archive_entry(
        self,
        path_or_bytes: bytes | bytearray | Path | str,
        *,
        object_key: str,
        version_key: str,
        occurrence: str,
        origin: Sequence[Mapping[str, Any]],
        version_no: int = 1,
        delivery_key: str | None = None,
        acl: str | None = None,
        kind: str = "document",
    ) -> tuple[dict[str, Any], bytes]:
        if occurrence == "direct":
            raise SchemaError("archive entry occurrence cannot be 'direct'", code="BadSchema")
        if not origin:
            raise SchemaError("archive entry requires non-empty origin chain", code="BadSchema")
        data = _read_input_bytes(path_or_bytes)
        sha = _sha256_hex(data)
        origin_list = [dict(step) for step in origin]
        resolved_acl = self.make_acl(
            object_key=object_key,
            occurrence=occurrence,
            origin=origin_list,
            acl=acl,
        )
        key = delivery_key or self.make_delivery_key(
            object_key=object_key,
            version_key=version_key,
            occurrence=occurrence,
            sha=sha,
            version_no=version_no,
        )
        manifest = validate_manifest(
            {
                "v": 1,
                "delivery_key": key,
                "external": {
                    "kind": kind,
                    "object_key": object_key,
                    "version_key": version_key,
                    "occurrence": occurrence,
                },
                "version_no": version_no,
                "origin": origin_list,
                "acl": resolved_acl,
                "bytes": len(data),
                "sha": sha,
            }
        )
        return manifest, data


class PolicyHook:
    """Fail-closed narrowing hook. Subclasses can only restrict or explicitly allow actions."""

    def before_ingest(self, manifest: Mapping[str, Any]) -> None:
        raise PolicyDeniedError("ingest_denied_by_default_policy", code="Denied")

    def before_read(self, receipt: Mapping[str, Any], query: Mapping[str, Any]) -> None:
        raise PolicyDeniedError("read_denied_by_default_policy", code="Denied")

    def before_consume(
        self,
        receipt: Mapping[str, Any],
        part: Mapping[str, Any],
        item: Mapping[str, Any],
    ) -> None:
        raise PolicyDeniedError("consume_denied_by_default_policy", code="Denied")

    def before_feedback(self, receipt: Mapping[str, Any], payload: Mapping[str, Any]) -> None:
        raise PolicyDeniedError("feedback_denied_by_default_policy", code="Denied")


class AllowAllPolicyHook(PolicyHook):
    """Explicit opt-in hook for isolated tests or trusted single-owner hosts."""

    def before_ingest(self, manifest: Mapping[str, Any]) -> None:
        return None

    def before_read(self, receipt: Mapping[str, Any], query: Mapping[str, Any]) -> None:
        return None

    def before_consume(
        self,
        receipt: Mapping[str, Any],
        part: Mapping[str, Any],
        item: Mapping[str, Any],
    ) -> None:
        return None

    def before_feedback(self, receipt: Mapping[str, Any], payload: Mapping[str, Any]) -> None:
        return None


class AllowlistPolicyHook(PolicyHook):
    """Default-deny policy restricting allowed ACLs, occurrences, and origin chains."""

    def __init__(
        self,
        *,
        allowed_acls: Sequence[str] = ("acl",),
        allow_direct: bool = True,
        allowed_paths: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        allow_read: bool = True,
        allow_feedback: bool = True,
    ) -> None:
        self.allowed_acls = frozenset(allowed_acls)
        self.allow_direct = allow_direct
        self.allowed_paths = {
            occ: [dict(step) for step in chain]
            for occ, chain in (allowed_paths or {}).items()
        }
        self.allow_read = allow_read
        self.allow_feedback = allow_feedback

    def before_ingest(self, manifest: Mapping[str, Any]) -> None:
        if manifest.get("acl") not in self.allowed_acls:
            raise PolicyDeniedError(f"acl_not_allowed:{manifest.get('acl')}", code="Denied")
        occ = manifest.get("external", {}).get("occurrence")
        origin = manifest.get("origin", [])
        if occ == "direct":
            if not self.allow_direct or origin:
                raise PolicyDeniedError("direct_ingest_denied", code="Denied")
            return
        expected = self.allowed_paths.get(occ)
        if expected is None or expected != origin:
            raise PolicyDeniedError(f"occurrence_path_denied:{occ}", code="Denied")

    def before_read(self, receipt: Mapping[str, Any], query: Mapping[str, Any]) -> None:
        if not self.allow_read or not receipt.get("replica_alive", False):
            raise PolicyDeniedError("read_denied", code="Denied")

    def before_consume(
        self,
        receipt: Mapping[str, Any],
        part: Mapping[str, Any],
        item: Mapping[str, Any],
    ) -> None:
        if not self.allow_read:
            raise PolicyDeniedError("consume_denied", code="Denied")

    def before_feedback(self, receipt: Mapping[str, Any], payload: Mapping[str, Any]) -> None:
        if not self.allow_feedback:
            raise PolicyDeniedError("feedback_denied", code="Denied")


class ResultConsumer:
    """Overridable consumer for paginated D18 host.read streams."""

    def on_part(self, receipt: Mapping[str, Any], part: Mapping[str, Any]) -> None:
        return None

    def on_item(
        self,
        receipt: Mapping[str, Any],
        part: Mapping[str, Any],
        item: Mapping[str, Any],
    ) -> None:
        return None

    def on_gap(self, receipt: Mapping[str, Any], part: Mapping[str, Any], reason: str) -> None:
        return None

    def on_complete(self, receipt: Mapping[str, Any], summary: Mapping[str, Any]) -> None:
        return None

    def save_cursor(self, receipt: Mapping[str, Any], cursor: dict[str, Any] | None) -> None:
        return None

    def load_cursor(self, receipt: Mapping[str, Any]) -> dict[str, Any] | None:
        return None


@dataclass
class CollectingResultConsumer(ResultConsumer):
    """Concrete consumer validating addresses, deduplicating items, and preserving gaps."""

    parts: list[dict[str, Any]] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)
    gaps: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] | None = None
    _seen_addresses: set[bytes] = field(default_factory=set, repr=False)
    _seen_parts: set[str] = field(default_factory=set, repr=False)
    _cursors: dict[str, dict[str, Any] | None] = field(default_factory=dict, repr=False)

    def on_part(self, receipt: Mapping[str, Any], part: Mapping[str, Any]) -> None:
        pid = str(part["id"])
        if pid not in self._seen_parts:
            self._seen_parts.add(pid)
            self.parts.append(dict(part))

    def on_item(
        self,
        receipt: Mapping[str, Any],
        part: Mapping[str, Any],
        item: Mapping[str, Any],
    ) -> None:
        addr = validate_address(item["address"])
        key = encode(addr)
        if key in self._seen_addresses:
            return
        self._seen_addresses.add(key)
        self.items.append({"address": addr, "value": item["value"]})

    def on_gap(self, receipt: Mapping[str, Any], part: Mapping[str, Any], reason: str) -> None:
        self.gaps.append({"part": part["id"], "ordinal": part["ordinal"], "reason": reason})

    def on_complete(self, receipt: Mapping[str, Any], summary: Mapping[str, Any]) -> None:
        self.summary = dict(summary)

    def save_cursor(self, receipt: Mapping[str, Any], cursor: dict[str, Any] | None) -> None:
        self._cursors[str(receipt["rev"])] = dict(cursor) if cursor is not None else None

    def load_cursor(self, receipt: Mapping[str, Any]) -> dict[str, Any] | None:
        cur = self._cursors.get(str(receipt["rev"]))
        return dict(cur) if cur is not None else None


class HostClient:
    """High-level host-side D18 client wrapping transport, manifest builder, and policy hook."""

    def __init__(
        self,
        transport: HostTransport,
        *,
        policy: PolicyHook | None = None,
        builder: IngestManifestBuilder | None = None,
    ) -> None:
        self.transport = transport
        self.policy = policy if policy is not None else PolicyHook()
        self.builder = builder if builder is not None else IngestManifestBuilder()

    def _validate_ingest_reply(self, reply: Mapping[str, Any]) -> dict[str, Any]:
        obj = json.loads(encode(dict(reply)))
        errors = list(_RESPONSE_VALIDATOR.iter_errors(obj))
        if errors:
            raise SchemaError(errors[0].message, code="BadSchema")
        if obj["status"] == "error":
            raise_for_wire_error(obj["error"], retry=obj["retry"])
        return obj["data"]

    def _validate_read_reply(self, reply: Mapping[str, Any]) -> dict[str, Any]:
        obj = json.loads(encode(dict(reply)))
        errors = list(_READ_VALIDATOR.iter_errors(obj))
        if errors:
            raise SchemaError(errors[0].message, code="BadSchema")
        if obj["status"] == "error":
            raise_for_wire_error(obj["error"], retry=obj["retry"])
        return obj["data"]

    def ingest(self, manifest: Mapping[str, Any], data: bytes) -> dict[str, Any]:
        checked = validate_manifest(manifest)
        if len(data) != checked["bytes"] or _sha256_hex(data) != checked["sha"]:
            raise ReceiptConflictError("manifest_bytes_or_sha_mismatch", code="Conflict")
        self.policy.before_ingest(checked)
        reply = self.transport.ingest(checked, data)
        result = self._validate_ingest_reply(reply)
        if result.get("state") != "accepted":
            raise SchemaError("expected_accepted_receipt", code="BadSchema")
        return result

    def status(self, manifest: Mapping[str, Any]) -> dict[str, Any]:
        checked = validate_manifest(manifest)
        reply = self.transport.status(checked)
        return self._validate_ingest_reply(reply)

    def recover_receipt(self, manifest: Mapping[str, Any]) -> dict[str, Any] | None:
        """Recover a durable receipt after a lost ingest response via host.status."""
        result = self.status(manifest)
        if result.get("state") == "accepted":
            return result
        if result.get("state") == "absent":
            return None
        raise SchemaError(f"unexpected_status_state:{result.get('state')}", code="BadSchema")

    def read_page(
        self,
        receipt: Mapping[str, Any],
        *,
        after: Mapping[str, Any] | None = None,
        limit: int = 128,
    ) -> dict[str, Any]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 128):
            raise SchemaError("page_limit_out_of_range", code="BadSchema")
        query: dict[str, Any] = {"page": {"limit": limit, "after": dict(after) if after else None}}
        self.policy.before_read(receipt, query)
        reply = self.transport.read(dict(receipt), query)
        return self._validate_read_reply(reply)

    def read_address(self, receipt: Mapping[str, Any], address: Mapping[str, Any]) -> dict[str, Any]:
        addr = validate_address(address)
        query = {"address": addr}
        self.policy.before_read(receipt, query)
        reply = self.transport.read(dict(receipt), query)
        return self._validate_read_reply(reply)

    def read_all(
        self,
        receipt: Mapping[str, Any],
        consumer: ResultConsumer,
        *,
        limit: int = 128,
        poll_attempts: int = 24,
        poll_interval_s: float = 0.1,
        max_pages: int = 10_000,
    ) -> dict[str, Any]:
        after = consumer.load_cursor(receipt)
        pages = 0
        items_count = 0
        gaps_count = 0
        seen_gap_parts: set[str] = set()
        last_meta: dict[str, Any] = {}

        while pages < max_pages:
            page_data = None
            for _ in range(max(1, poll_attempts)):
                res = self.read_page(receipt, after=after, limit=limit)
                state = res["state"]
                if state == "page":
                    page_data = res
                    break
                if state == "pending":
                    time.sleep(poll_interval_s)
                    continue
                if state == "failed":
                    raise HostClientError(res["reason"], code=res["reason"])
                raise SchemaError(f"unexpected_read_state:{state}", code="BadSchema")
            if page_data is None:
                raise AuthorityUnavailableError("snapshot_pending_timeout", code="Unavailable")

            pages += 1
            part = page_data["part"]
            consumer.on_part(receipt, part)
            if part["state"] == "gap" and str(part["id"]) not in seen_gap_parts:
                seen_gap_parts.add(str(part["id"]))
                gaps_count += 1
                consumer.on_gap(receipt, part, part["reason"] or "gap")

            for item in page_data["items"]:
                self.policy.before_consume(receipt, part, item)
                consumer.on_item(receipt, part, item)
                items_count += 1

            after = page_data["next"]
            consumer.save_cursor(receipt, after)
            last_meta = {
                "space": page_data["space"],
                "rev": page_data["rev"],
                "snap": page_data["snap"],
                "reader": page_data["reader"],
                "inventory": page_data["inventory"],
                "expected": page_data["expected"],
                "reason": page_data["reason"],
            }
            if after is None:
                summary = {
                    **last_meta,
                    "pages": pages,
                    "items": items_count,
                    "gaps": gaps_count,
                }
                consumer.on_complete(receipt, summary)
                return summary
        raise HostClientError("pagination_limit_exceeded", code="Limit")

    def register_feedback(
        self,
        receipt: Mapping[str, Any],
        feedback_payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        checked = validate_feedback(feedback_payload)
        self.policy.before_feedback(receipt, checked)
        reply = self.transport.feedback(dict(receipt), checked)
        if reply.get("status") == "error":
            raise_for_wire_error(str(reply.get("error", "Unavailable")), retry=str(reply.get("retry", "none")))
        return dict(reply.get("data") or reply)
