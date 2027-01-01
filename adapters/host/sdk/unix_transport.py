"""Direct D18 Wire v1 transports: AF_UNIX socket client and local binary wrapper."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import struct
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from adapters.wire import encode

from .capabilities import CAPABILITIES_SHA, validate_capabilities
from .errors import AuthorityUnavailableError, ReceiptConflictError, SchemaError, TransportLostError
from .schemas import (
    _CONTENT_SHA,
    _DETAILS_SHA,
    _READ_VALIDATOR,
    _RESPONSE_VALIDATOR,
    _ROOT,
    ValidatedReply,
    validate_profile_reply,
)

_MAX_FRAME = 1 << 20
_CHUNK_SIZE = 65_536
_MAX_RESULT = 25 << 20
_INGEST_SCHEMA_BYTES = (_ROOT / "schemas/host/v1/host-ingest.json").read_bytes()
_READ_SCHEMA_BYTES = (_ROOT / "schemas/host/v1/host-read.json").read_bytes()
_INGEST_SCHEMA_SHA = hashlib.sha256(_INGEST_SCHEMA_BYTES).hexdigest()
_READ_SCHEMA_SHA = hashlib.sha256(_READ_SCHEMA_BYTES).hexdigest()
_MAX_INGEST_BYTES = 12 << 20
MAX_INGEST_BYTES = _MAX_INGEST_BYTES


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise TransportLostError("socket_eof", code="Unavailable", retry="lookup")
        buf.extend(chunk)
    return bytes(buf)


def _send_frame(sock: socket.socket, kind: int, payload: bytes) -> None:
    if len(payload) > _MAX_FRAME:
        raise SchemaError("frame_too_large", code="Limit")
    sock.sendall(struct.pack(">BI", kind, len(payload)) + payload)


def _recv_frame(sock: socket.socket) -> tuple[int, bytes]:
    head = _recv_exact(sock, 5)
    kind, length = struct.unpack(">BI", head)
    if length < 1 or length > _MAX_FRAME:
        raise SchemaError("invalid_frame_length", code="BadSchema")
    return kind, _recv_exact(sock, length)


def _request_sha(source: str, manifest: dict[str, Any]) -> str:
    payload = encode(["host-ingest/1", source, manifest])
    return hashlib.sha256(payload).hexdigest()


class UnixSocketTransport:
    """Pure Python Wire v1 client over /ipc/library.sock (no Docker CLI or SQL access)."""

    def __init__(
        self,
        socket_path: str | Path = "/ipc/library.sock",
        *,
        source: str = "host",
        timeout_s: float = 30.0,
        max_bytes: int = _MAX_INGEST_BYTES,
        error_details: bool = False,
        content_summary: bool = False,
    ) -> None:
        self.socket_path = str(socket_path)
        self.source = source
        self.timeout_s = timeout_s
        self.max_bytes = max_bytes
        self.error_details = error_details
        self.content_summary = content_summary

    def _connect(self) -> socket.socket:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout_s)
        try:
            sock.connect(self.socket_path)
        except OSError as exc:
            sock.close()
            raise AuthorityUnavailableError(str(exc), code="Unavailable", retry="lookup") from exc
        return sock

    def _handshake(self, sock: socket.socket, hello_payload: dict[str, Any]) -> dict[str, Any]:
        if self.content_summary and hello_payload["protocol"] == "host-read/1":
            hello_payload = {**hello_payload, "content_summary": _CONTENT_SHA}
        if self.error_details:
            hello_payload = {**hello_payload, "error_details": _DETAILS_SHA}
        hello = {"v": 1, "id": "hello", "op": "hello", "payload": hello_payload}
        _send_frame(sock, 1, encode(hello))
        kind, raw = _recv_frame(sock)
        if kind != 4:
            raise SchemaError("expected_hello_response", code="BadSchema")
        ack = json.loads(raw.decode("utf-8"))
        if ack.get("id") != "hello" or ack.get("status") != "ok" or ack.get("data") != hello_payload:
            raise SchemaError("hello_handshake_mismatch", code="BadSchema")
        return ack

    def health_check(self) -> dict[str, Any]:
        """Verify live D18 Unix-socket reachability and host-read/1 protocol/schema compatibility."""
        hello_payload = {
            "protocol": "host-read/1",
            "schema": _READ_SCHEMA_SHA,
            "max_items": 128,
            "max_result": _MAX_RESULT,
            "chunk": _CHUNK_SIZE,
        }
        try:
            with self._connect() as sock:
                ack = self._handshake(sock, hello_payload)
        except OSError as exc:
            raise TransportLostError(str(exc), code="Unavailable", retry="lookup") from exc
        return {
            "ok": True,
            "protocol": "host-read/1",
            "epoch": ack.get("epoch"),
            "socket": self.socket_path,
        }

    def _ingest_profile(
        self,
        manifest: dict[str, Any],
        data: bytes | None,
        *,
        op: str,
        req_id: str,
    ) -> dict[str, Any]:
        hello_payload = {
            "protocol": "host-ingest/1",
            "max_bytes": self.max_bytes,
            "chunk": _CHUNK_SIZE,
            "schema": _INGEST_SCHEMA_SHA,
        }
        try:
            with self._connect() as sock:
                ack = self._handshake(sock, hello_payload)
                envelope = {"v": 1, "op": op, "id": req_id, "payload": manifest}
                _send_frame(sock, 1, encode(envelope))
                if data is not None:
                    try:
                        for offset in range(0, len(data), _CHUNK_SIZE):
                            _send_frame(sock, 2, data[offset : offset + _CHUNK_SIZE])
                        end_payload = struct.pack(">Q", len(data)) + hashlib.sha256(data).digest()
                        _send_frame(sock, 3, end_payload)
                    except (BrokenPipeError, ConnectionResetError):
                        # Server may reject upfront (e.g. Limit) with frame 4 before reading body.
                        pass
                kind, raw = _recv_frame(sock)
        except OSError as exc:
            raise TransportLostError(str(exc), code="Unavailable", retry="lookup") from exc
        if kind != 4:
            raise SchemaError("expected_response_frame", code="BadSchema")
        reply = json.loads(raw.decode("utf-8"))
        if op == "host.capabilities":
            checked = validate_capabilities(reply, detailed=self.error_details)
            if checked["epoch"] != ack.get("epoch") or checked["data"]["limits"]["read_bytes"] != self.max_bytes:
                raise SchemaError("capabilities_handshake_mismatch", code="BadSchema")
            return checked
        validate_profile_reply(reply, reading=False, detailed=self.error_details, validator=_RESPONSE_VALIDATOR)
        if reply.get("id") != req_id or reply.get("v") != 1:
            raise SchemaError("response_correlation_mismatch", code="BadSchema")
        if reply.get("data") and reply["data"].get("state") == "accepted":
            expected_sha = _request_sha(self.source, manifest)
            if reply["data"].get("request_sha") != expected_sha:
                raise ReceiptConflictError("request_sha_mismatch", code="Conflict")
        return ValidatedReply(reply, schema_kind="response")

    def capabilities(self) -> dict[str, Any]:
        return self._ingest_profile({"schema": CAPABILITIES_SHA}, None, op="host.capabilities", req_id="capabilities")

    def ingest(self, manifest: dict[str, Any], data: bytes) -> dict[str, Any]:
        return self._ingest_profile(manifest, data, op="host.ingest", req_id="send")

    def status(self, manifest: dict[str, Any]) -> dict[str, Any]:
        return self._ingest_profile(manifest, None, op="host.status", req_id="send")

    def read(self, receipt: dict[str, Any], query: dict[str, Any]) -> dict[str, Any]:
        hello_payload = {
            "protocol": "host-read/1",
            "schema": _READ_SCHEMA_SHA,
            "max_items": 128,
            "max_result": _MAX_RESULT,
            "chunk": _CHUNK_SIZE,
        }
        req_id = "read"
        request = {"v": 1, "op": "host.read", "id": req_id, "payload": {"receipt": receipt, "query": query}}
        _READ_VALIDATOR.validate(request)
        body = bytearray()
        ended = False
        try:
            with self._connect() as sock:
                self._handshake(sock, hello_payload)
                _send_frame(sock, 1, encode(request))
                while True:
                    kind, raw = _recv_frame(sock)
                    if kind == 2 and not ended:
                        if len(body) + len(raw) > _MAX_RESULT:
                            raise SchemaError("stream_result_too_large", code="Limit")
                        body.extend(raw)
                    elif kind == 3 and not ended and body and len(raw) == 40:
                        expected_len = struct.unpack(">Q", raw[:8])[0]
                        if expected_len != len(body) or raw[8:] != hashlib.sha256(body).digest():
                            raise ReceiptConflictError("stream_digest_mismatch", code="Corrupt")
                        ended = True
                    elif kind == 4:
                        reply = json.loads(raw.decode("utf-8"))
                        if not isinstance(reply, dict):
                            raise SchemaError("expected_reply_object", code="BadSchema")
                        if body:
                            expected_meta = {
                                "state": "stream",
                                "bytes": len(body),
                                "sha": hashlib.sha256(body).hexdigest(),
                            }
                            if not ended or reply.get("status") != "ok" or reply.get("data") != expected_meta:
                                raise ReceiptConflictError("stream_metadata_mismatch", code="Corrupt")
                            reply["data"] = json.loads(body.decode("utf-8"))
                        validate_profile_reply(
                            reply,
                            reading=True,
                            detailed=self.error_details,
                            validator=_READ_VALIDATOR,
                            content_summary=self.content_summary,
                        )
                        if reply.get("status") == "ok" and reply.get("id") != req_id:
                            raise SchemaError("read_correlation_mismatch", code="BadSchema")
                        return ValidatedReply(reply, schema_kind="read")
                    else:
                        raise SchemaError(f"unexpected_wire_frame:{kind}", code="BadSchema")
        except OSError as exc:
            raise TransportLostError(str(exc), code="Unavailable", retry="lookup") from exc

    def feedback(self, receipt: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        raise AuthorityUnavailableError("feedback_transport_not_configured", code="Unavailable", retry="none")


class UnidockBinaryTransport:
    """Invokes the local /unidock binary directly inside a mounted /ipc sidecar (no Docker socket)."""

    def __init__(
        self,
        binary: str | Path = "/unidock",
        *,
        local_binding: str | None = None,
        host_binding: str | None = None,
        timeout_s: float = 60.0,
        scratch_dir: str | Path | None = None,
        stream: bool = False,
    ) -> None:
        self.binary = str(binary)
        self.local_binding = local_binding or os.environ.get("FS_LOCAL") or "11001:33:local"
        self.host_binding = host_binding or os.environ.get("FS_HOST") or "11002:33:host"
        self.timeout_s = timeout_s
        self.scratch_dir = Path(scratch_dir) if scratch_dir is not None else None
        self.stream = stream

    def _env(self) -> dict[str, str]:
        return {
            **os.environ,
            "FS_LOCAL": self.local_binding,
            "FS_HOST": self.host_binding,
        }

    def _run_binary(self, cmd: list[str], *, pass_fds: tuple[int, ...] = ()) -> dict[str, Any]:
        try:
            proc = subprocess.run(  # noqa: S603
                cmd,
                env=self._env(),
                capture_output=True,
                timeout=self.timeout_s,
                pass_fds=pass_fds,
            )
        except subprocess.TimeoutExpired as exc:
            raise TransportLostError("transport_timeout", code="Unavailable", retry="lookup") from exc
        if not proc.stdout:
            raise AuthorityUnavailableError(
                proc.stderr.decode("utf-8", errors="replace").strip() or "empty_reply",
                code="Unavailable",
                retry="lookup",
            )
        reply = json.loads(proc.stdout.decode("utf-8"))
        _RESPONSE_VALIDATOR.validate(reply)
        if proc.returncode != 0 and reply.get("status") != "error":
            raise TransportLostError("transport_failed", code="Unavailable", retry="lookup")
        return ValidatedReply(reply, schema_kind="response")

    def _call_via_memfd(self, op: str, manifest: dict[str, Any], data: bytes | None) -> dict[str, Any]:
        if not hasattr(os, "memfd_create"):
            raise AuthorityUnavailableError("memfd_unsupported", code="Unavailable", retry="none")
        manifest_bytes = encode(manifest)
        payload_bytes = data if data is not None else b""
        data_fd = os.memfd_create("unidock-payload", 0)
        manifest_fd = os.memfd_create("unidock-manifest", 0)
        try:
            for fd, blob in ((data_fd, payload_bytes), (manifest_fd, manifest_bytes)):
                view = memoryview(blob)
                written = 0
                while written < len(view):
                    written += os.write(fd, view[written:])
                os.lseek(fd, 0, os.SEEK_SET)
            cmd = [self.binary, op, f"/proc/self/fd/{data_fd}", f"@/proc/self/fd/{manifest_fd}"]
            return self._run_binary(cmd, pass_fds=(data_fd, manifest_fd))
        finally:
            os.close(data_fd)
            os.close(manifest_fd)

    def _call_via_scratch_dir(
        self, op: str, manifest: dict[str, Any], data: bytes | None, base_dir: Path
    ) -> dict[str, Any]:
        if base_dir.is_symlink() or not base_dir.is_dir():
            raise SchemaError(f"scratch_dir must be a regular directory: {base_dir}", code="BadSchema")
        with tempfile.TemporaryDirectory(prefix="fs-", dir=base_dir) as tmp:
            folder = Path(tmp)
            os.chmod(folder, 0o700)
            manifest_path = folder / "manifest.json"
            data_path = folder / "payload.bin"
            manifest_path.write_bytes(encode(manifest))
            os.chmod(manifest_path, 0o600)
            data_path.write_bytes(data if data is not None else b"")
            os.chmod(data_path, 0o600)
            return self._run_binary([self.binary, op, str(data_path), f"@{manifest_path}"])

    def _stage_and_call(self, op: str, manifest: dict[str, Any], data: bytes | None) -> dict[str, Any]:
        if self.stream:
            return self._call_via_memfd(op, manifest, data)
        if self.scratch_dir is not None:
            return self._call_via_scratch_dir(op, manifest, data, self.scratch_dir)
        from ops.scratch import Scratch

        with Scratch() as tmp:
            folder = Path(tmp)
            manifest_path = folder / "manifest.json"
            manifest_path.write_bytes(encode(manifest))
            data_path = folder / "payload.bin"
            data_path.write_bytes(data if data is not None else b"")
            return self._run_binary([self.binary, op, str(data_path), f"@{manifest_path}"])

    def ingest(self, manifest: dict[str, Any], data: bytes) -> dict[str, Any]:
        return self._stage_and_call("send", manifest, data)

    def status(self, manifest: dict[str, Any]) -> dict[str, Any]:
        return self._stage_and_call("status", manifest, None)

    def read(self, receipt: dict[str, Any], query: dict[str, Any]) -> dict[str, Any]:
        request = {"v": 1, "op": "host.read", "id": "read", "payload": {"receipt": receipt, "query": query}}
        _READ_VALIDATOR.validate(request)
        try:
            proc = subprocess.run(  # noqa: S603
                [self.binary, "host-read"],
                input=encode(request),
                env=self._env(),
                capture_output=True,
                timeout=self.timeout_s,
            )
        except subprocess.TimeoutExpired as exc:
            raise TransportLostError("read_timeout", code="Unavailable", retry="lookup") from exc
        if not proc.stdout:
            raise AuthorityUnavailableError(
                proc.stderr.decode("utf-8", errors="replace").strip() or "empty_read_reply",
                code="Unavailable",
                retry="lookup",
            )
        reply = json.loads(proc.stdout.decode("utf-8"))
        _READ_VALIDATOR.validate(reply)
        return ValidatedReply(reply, schema_kind="read")

    def feedback(self, receipt: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        raise AuthorityUnavailableError("feedback_transport_not_configured", code="Unavailable", retry="none")
