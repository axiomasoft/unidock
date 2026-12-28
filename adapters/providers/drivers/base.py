"""AgentDriver Protocol and isolated CliDriverBase (Scratch, prlimit, killpg, max_retries=0)."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from adapters.providers.media import PreparedMedia
from adapters.providers.models import (
    AgentProfile,
    AgentProvenance,
    AgentResponse,
    AvailabilityStatus,
)
from adapters.providers.protocol import (
    assert_no_forbidden_keys,
    validate_observation_first_response,
)
from adapters.providers.schemas import validate_against_schema
from adapters.providers.tasks import TaskSpec
from ops.scratch import Scratch

_STDERR_EXCERPT_LIMIT = 4096
_MAX_AUTH_FILE_BYTES = 1 << 20


class AgentDriver(Protocol):
    driver_id: str
    max_retries: int

    def check_availability(self, profile: AgentProfile) -> AvailabilityStatus: ...

    def is_available(self, profile: AgentProfile) -> tuple[bool, str | None]: ...

    def execute(
        self,
        profile: AgentProfile,
        task_spec: TaskSpec,
        media: PreparedMedia,
        rendered_prompt: str,
        schema_doc: dict[str, Any],
        schema_sha: str,
        *,
        targets: tuple[str, ...] = ("value",),
        task_meta: Mapping[str, Any] | None = None,
    ) -> AgentResponse: ...


def minimal_env(home: Path, *, extra_path: str | None = None) -> dict[str, str]:
    path_val = "/usr/local/bin:/usr/bin:/bin"
    if extra_path and extra_path not in path_val.split(":"):
        path_val = f"{path_val}:{extra_path}"
    return {"HOME": str(home), "PATH": path_val, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}


def read_bounded(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError("invalid_output_file")
    with path.open("rb") as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise ValueError("output_limit_exceeded")
    return data


def read_stderr_excerpt(path: Path, limit: int = _STDERR_EXCERPT_LIMIT) -> bytes:
    """Read at most `limit` bytes from a regular non-symlink stderr file."""
    if path.is_symlink() or not path.is_file():
        return b""
    with path.open("rb") as fh:
        return fh.read(limit)


def unwrap_scalar_json(val: Any) -> Any:
    """Unwrap single-key `{"value": ...}` scalar JSON wrappers emitted by some CLIs."""
    if isinstance(val, str):
        s = val.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                inner = json.loads(s)
                if isinstance(inner, dict) and "value" in inner and len(inner) == 1:
                    return inner["value"]
            except ValueError:
                pass
    return val


def stage_auth_files(
    auth_root: Path,
    dest_home: Path,
    rel_paths: Sequence[str],
    *,
    max_bytes: int = _MAX_AUTH_FILE_BYTES,
) -> None:
    """Copy only allowlisted regular auth config files into an isolated scratch HOME."""
    resolved_root = auth_root.resolve()
    resolved_dest = dest_home.resolve()
    for rel in rel_paths:
        src = auth_root / rel
        if src.is_symlink() or not src.is_file():
            continue
        if not src.resolve().is_relative_to(resolved_root):
            continue
        data = read_bounded(src, max_bytes)
        dst = dest_home / rel
        if not dst.resolve().is_relative_to(resolved_dest):
            continue
        dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        dst.write_bytes(data)
        dst.chmod(0o600)


def validate_driver_output(
    parsed: Any,
    task_spec: TaskSpec,
    schema_doc: Mapping[str, Any],
    targets: tuple[str, ...],
) -> dict[str, Any]:
    if task_spec.response_mode == "observation_first":
        slots = validate_observation_first_response(parsed, targets)
        return {"slots": slots}
    if task_spec.response_mode == "json_schema":
        if not isinstance(parsed, dict):
            raise ValueError("cli_json_schema_mismatch")
        validate_against_schema(parsed, schema_doc)
        return parsed
    if not isinstance(parsed, dict) or set(parsed.keys()) != set(targets):
        raise ValueError("cli_schema_mismatch")
    for val in parsed.values():
        if val is not None and not isinstance(val, str):
            raise ValueError("cli_value_type")
    return parsed


class CliDriverBase:
    """Shared isolated subprocess execution base for CLI agent drivers."""

    driver_id: str = ""
    max_retries: int = 0

    def _resolve_binary(self, profile: AgentProfile) -> str | None:
        if profile.binary_path:
            p = Path(profile.binary_path)
            if p.is_symlink() or not p.is_file() or not os.access(p, os.X_OK):
                return None
            return str(p)
        return shutil.which(self.driver_id)

    def check_availability(self, profile: AgentProfile) -> AvailabilityStatus:
        if self._resolve_binary(profile) is None:
            return AvailabilityStatus.unavailable(f"{self.driver_id}_binary_not_found")
        return AvailabilityStatus.ok()

    def is_available(self, profile: AgentProfile) -> tuple[bool, str | None]:
        st = self.check_availability(profile)
        return st.available, st.reason

    def _prepare_env(self, cwd: Path, binary: str, profile: AgentProfile) -> dict[str, str]:
        return minimal_env(cwd, extra_path=str(Path(binary).parent))

    def _prepare_schema(self, schema_doc: Mapping[str, Any]) -> dict[str, Any]:
        return dict(schema_doc)

    def _build_command(
        self,
        binary: str,
        profile: AgentProfile,
        *,
        task_path: Path,
        schema_path: Path,
        image_paths: tuple[Path, ...],
        pdf_path: Path | None,
        out_path: Path,
        work_dir: Path,
        rendered_prompt: str,
        targets: tuple[str, ...],
        response_mode: str,
    ) -> tuple[list[str], bytes]:
        raise NotImplementedError

    def _parse_output(
        self,
        stdout: bytes,
        out_path: Path,
        profile: AgentProfile,
        task_spec: TaskSpec,
        schema_doc: Mapping[str, Any],
        targets: tuple[str, ...],
    ) -> tuple[dict[str, Any], str | None]:
        raise NotImplementedError

    def _run_subprocess(
        self,
        argv: list[str],
        stdin_bytes: bytes,
        cwd: Path,
        env: dict[str, str],
        profile: AgentProfile,
    ) -> tuple[int, bytes, bytes]:
        max_out = profile.input_limits.max_output_bytes
        full_cmd = argv
        if profile.memory_limit_mb > 0:
            prlimit = shutil.which("prlimit")
            if not prlimit:
                raise RuntimeError("prlimit_unavailable")
            mem_bytes = profile.memory_limit_mb * 1024 * 1024
            full_cmd = [
                prlimit,
                f"--as={mem_bytes}",
                f"--fsize={max(65536, max_out * 2)}",
                "--core=0",
                "--",
                *argv,
            ]
        stdout_path = cwd / "stdout.bin"
        stderr_path = cwd / "stderr.bin"
        with stdout_path.open("xb") as out_fh, stderr_path.open("xb") as err_fh:
            proc = subprocess.Popen(  # noqa: S603
                full_cmd,
                stdin=subprocess.PIPE,
                stdout=out_fh,
                stderr=err_fh,
                cwd=str(cwd),
                env=env,
                start_new_session=True,
            )
            try:
                proc.communicate(input=stdin_bytes, timeout=profile.timeout_s)
            finally:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        return proc.returncode, read_bounded(stdout_path, max_out), read_stderr_excerpt(stderr_path)

    def _make_provenance(
        self,
        profile: AgentProfile,
        media: PreparedMedia,
        schema_sha: str,
        elapsed_ms: int,
        *,
        reported_model: str | None = None,
    ) -> AgentProvenance:
        return AgentProvenance(
            driver=self.driver_id,
            profile_id=profile.profile_id,
            model=profile.model,
            model_family=profile.model_family,
            effort=profile.effort,
            reported_model=reported_model,
            model_verified=(reported_model == profile.model) if reported_model else False,
            model_identity_source="reported" if reported_model else "cli_arg_only",
            input_sha256=media.input_sha256,
            schema_sha256=schema_sha,
            latency_ms=elapsed_ms,
            unit="launch",
            usage=1,
        )

    def _stage_workspace(
        self,
        root: Path,
        media: PreparedMedia,
        payload: dict[str, Any],
        wire_schema: Mapping[str, Any],
    ) -> tuple[Path, Path, tuple[Path, ...], Path | None, Path]:
        in_dir = root / "in"
        out_dir = root / "out"
        in_dir.mkdir(mode=0o700)
        out_dir.mkdir(mode=0o700)
        image_paths: list[Path] = []
        for idx, raw_png in enumerate(media.image_bytes_list):
            p = in_dir / ("evidence.png" if idx == 0 else f"evidence_{idx}.png")
            p.write_bytes(raw_png)
            image_paths.append(p)
        staged_pdf: Path | None = None
        if media.pdf_path is not None:
            staged_pdf = in_dir / "source.pdf"
            staged_pdf.write_bytes(media.pdf_path.read_bytes())
        staged_payload = dict(payload)
        staged_payload["image_files"] = [p.name for p in image_paths]
        if staged_pdf is not None:
            staged_payload["pdf_file"] = staged_pdf.name
        schema_path = in_dir / "schema.json"
        schema_path.write_text(json.dumps(wire_schema, ensure_ascii=False), encoding="utf-8")
        task_path = in_dir / "task.json"
        task_path.write_text(json.dumps(staged_payload, ensure_ascii=False), encoding="utf-8")
        return task_path, schema_path, tuple(image_paths), staged_pdf, out_dir / "result.json"

    def _finalize_identity(
        self,
        profile: AgentProfile,
        media: PreparedMedia,
        schema_sha: str,
        elapsed_ms: int,
        parsed: dict[str, Any],
        reported_model: str | None,
    ) -> AgentResponse:
        prov = self._make_provenance(profile, media, schema_sha, elapsed_ms, reported_model=reported_model)
        if reported_model is not None and profile.verify_model_identity and reported_model != profile.model:
            return AgentResponse("MODEL_MISMATCH", data=parsed, provenance=prov, gaps=("model_identity_mismatch",))
        if reported_model is None and profile.require_reported_model:
            return AgentResponse("MODEL_UNVERIFIED", data=parsed, provenance=prov, gaps=("model_identity_unreported",))
        return AgentResponse("OK", data=parsed, provenance=prov)

    def execute(
        self,
        profile: AgentProfile,
        task_spec: TaskSpec,
        media: PreparedMedia,
        rendered_prompt: str,
        schema_doc: dict[str, Any],
        schema_sha: str,
        *,
        targets: tuple[str, ...] = ("value",),
        task_meta: Mapping[str, Any] | None = None,
    ) -> AgentResponse:
        start = time.monotonic_ns()
        binary = self._resolve_binary(profile)
        if binary is None:
            return AgentResponse("ENGINE_UNAVAILABLE", gaps=(f"{self.driver_id}_binary_not_found",))
        payload = dict(task_meta or {})
        payload.update(
            {"instruction": rendered_prompt, "blind_pixels_only": bool(task_spec.blind_first), "max_retries": 0}
        )
        if task_spec.blind_first:
            assert_no_forbidden_keys(payload)
        wire_schema = self._prepare_schema(schema_doc)
        try:
            with Scratch() as folder:
                root = Path(folder)
                task_path, schema_path, img_paths, pdf_path, out_path = self._stage_workspace(
                    root, media, payload, wire_schema
                )
                argv, stdin_bytes = self._build_command(
                    binary,
                    profile,
                    task_path=task_path,
                    schema_path=schema_path,
                    image_paths=img_paths,
                    pdf_path=pdf_path,
                    out_path=out_path,
                    work_dir=root,
                    rendered_prompt=rendered_prompt,
                    targets=targets,
                    response_mode=task_spec.response_mode,
                )
                rc, stdout, stderr = self._run_subprocess(
                    argv, stdin_bytes, root, self._prepare_env(root, binary, profile), profile
                )
                elapsed_ms = (time.monotonic_ns() - start) // 1_000_000
                if rc != 0:
                    prov = self._make_provenance(profile, media, schema_sha, elapsed_ms)
                    return AgentResponse(
                        "CLI_ERROR",
                        provenance=prov,
                        gaps=(f"{self.driver_id}_exit_{rc}",),
                        raw_meta={"stderr_excerpt": stderr.decode("utf-8", errors="replace")[:256]},
                    )
                parsed, reported_model = self._parse_output(stdout, out_path, profile, task_spec, schema_doc, targets)
        except subprocess.TimeoutExpired:
            elapsed_ms = (time.monotonic_ns() - start) // 1_000_000
            return AgentResponse(
                "TIMEOUT",
                provenance=self._make_provenance(profile, media, schema_sha, elapsed_ms),
                gaps=(f"{self.driver_id}_timeout",),
            )
        except Exception as exc:
            elapsed_ms = (time.monotonic_ns() - start) // 1_000_000
            if isinstance(exc, RuntimeError) and str(exc) == "prlimit_unavailable":
                return AgentResponse("ENGINE_UNAVAILABLE", gaps=("prlimit_unavailable",))
            return AgentResponse(
                "INVALID_OUTPUT",
                provenance=self._make_provenance(profile, media, schema_sha, elapsed_ms),
                gaps=(f"{self.driver_id}_invalid_output:{type(exc).__name__}",),
                raw_meta={"error_detail": " ".join(str(exc).split())[:200]},
            )
        return self._finalize_identity(profile, media, schema_sha, elapsed_ms, parsed, reported_model)
