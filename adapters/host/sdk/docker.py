"""Default Docker IPC transport invoking only the isolated unidock client container."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Protocol

from adapters.host.client import HOST
from adapters.host.client import read as docker_host_read
from adapters.wire import encode

from .errors import AuthorityUnavailableError, SourceDeniedError, TransportLostError
from .schemas import _RESPONSE_VALIDATOR, _ROOT


class HostTransport(Protocol):
    """Transport boundary connecting HostClient to unidock (no SQL, no volume access)."""

    def ingest(self, manifest: dict[str, Any], data: bytes) -> dict[str, Any]: ...
    def status(self, manifest: dict[str, Any]) -> dict[str, Any]: ...
    def read(self, receipt: dict[str, Any], query: dict[str, Any]) -> dict[str, Any]: ...
    def feedback(self, receipt: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]: ...


class DockerClientTransport:
    """Default IPC transport invoking only the isolated unidock client container over Unix socket."""

    def __init__(
        self,
        *,
        project: str = "unidock-local",
        user: str = HOST,
        image: str = "unidock/application:current",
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
            proc = subprocess.run(cmd, capture_output=True, timeout=self.timeout_s)  # noqa: S603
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
