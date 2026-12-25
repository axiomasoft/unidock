"""Direct configurable CLI adapters for Antigravity CLI (AGY) and Codex CLI.

No broker/AgentHub. Disabled by default; requires explicit opt-in config and feeds
only a bounded EvidenceBundle inside an isolated local Scratch() directory.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time
from typing import Any

from adapters.ocr.cascade.evidence import EvidenceBundle
from adapters.ocr.engines.registry import EngineRequest, EngineResult, EngineSpec, EngineTier
from adapters.providers.protocol import schema as target_schema
from ops.scratch import Scratch


_UNSAFE_EXTRA = ("--sandbox", "--dangerously", "--yolo", "--full-auto", "--add-dir", "--web-search", "--mode")


@dataclass(frozen=True)
class DirectCliConfig:
    agy_enabled: bool = False
    codex_enabled: bool = False
    model: str = ""
    timeout_s: float = 120.0
    max_calls_per_run: int = 16
    max_output_bytes: int = 65536
    memory_limit_mb: int = 512
    binary_path: str | None = None
    extra_args: tuple[str, ...] = ()
    auth_home: str | None = None
    verify_model_identity: bool = True
    require_reported_model: bool = False

    def validate_for(self, route: str) -> str | None:
        if (route == "agy" and not self.agy_enabled) or (route == "codex" and not self.codex_enabled):
            return "agent_disabled"
        if not self.model.strip():
            return "model_not_configured"
        if self.timeout_s <= 0 or self.timeout_s > 600:
            return "invalid_timeout"
        if self.max_calls_per_run < 0 or self.max_output_bytes <= 0 or self.memory_limit_mb < 0:
            return "invalid_limits"
        if self.auth_home is not None:
            p = Path(self.auth_home)
            if not p.is_absolute() or p.is_symlink() or not p.is_dir():
                return "invalid_auth_home"
        if any(a.split("=", 1)[0].startswith(_UNSAFE_EXTRA) for a in self.extra_args):
            return "unsafe_extra_args"
        return None


def _minimal_env(home: Path, *, extra_path: str | None = None) -> dict[str, str]:
    path_val = "/usr/local/bin:/usr/bin:/bin"
    if extra_path and extra_path not in path_val.split(":"):
        path_val = f"{path_val}:{extra_path}"
    return {"HOME": str(home), "PATH": path_val, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}


def _read_bounded(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError("invalid_output_file")
    with path.open("rb") as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise ValueError("output_limit_exceeded")
    return data


def _extract_bundle(request: EngineRequest) -> EvidenceBundle | None:
    bundle = request.metadata.get("bundle")
    return bundle if isinstance(bundle, EvidenceBundle) else None


class DirectCliAdapter:
    """Base EngineAdapter executing one bounded CLI launch per EvidenceBundle."""

    route: str = ""
    max_retries: int = 0

    def __init__(self, config: DirectCliConfig | None = None) -> None:
        self.config = config or DirectCliConfig()
        enabled = (
            self.config.agy_enabled if self.route == "agy" else self.config.codex_enabled
        )
        self.spec = EngineSpec(
            engine_id=self.route,
            version=self.config.model or f"{self.route}-unconfigured",
            tier=EngineTier.AGENT,
            requires_gpu=False,
            enabled=enabled,
        )
        self.calls_used: int = 0

    def reset_quota(self) -> None:
        self.calls_used = 0

    def _resolve_binary(self) -> str | None:
        if self.config.binary_path:
            p = Path(self.config.binary_path)
            if p.is_file() and os.access(p, os.X_OK):
                return str(p)
            return None
        return shutil.which(self.route)

    def _build_command(
        self,
        binary: str,
        *,
        task_path: Path,
        schema_path: Path,
        image_path: Path,
        out_path: Path,
        work_dir: Path,
        targets: tuple[str, ...] = ("value",),
    ) -> tuple[list[str], bytes]:
        raise NotImplementedError

    def _parse_output(
        self, stdout: bytes, out_path: Path, targets: tuple[str, ...]
    ) -> tuple[dict[str, Any], str | None]:
        raise NotImplementedError

    def _prepare_env(self, cwd: Path, binary: str) -> dict[str, str]:
        extra_path = str(Path(binary).parent)
        if self.config.auth_home is None:
            return _minimal_env(cwd, extra_path=extra_path)
        auth_root = Path(self.config.auth_home)
        if self.route == "agy":
            return _minimal_env(auth_root, extra_path=extra_path)
        env = _minimal_env(cwd, extra_path=extra_path)
        codex_home = cwd / ".codex"
        codex_home.mkdir(mode=0o700, exist_ok=True)
        src_auth = auth_root / ".codex" / "auth.json"
        if src_auth.is_file() and not src_auth.is_symlink():
            dst_auth = codex_home / "auth.json"
            dst_auth.write_bytes(src_auth.read_bytes())
            dst_auth.chmod(0o600)
        env["CODEX_HOME"] = str(codex_home)
        return env

    def _run_subprocess(
        self,
        argv: list[str],
        stdin_bytes: bytes,
        cwd: Path,
        env: dict[str, str],
    ) -> tuple[int, bytes, bytes]:
        prlimit = shutil.which("prlimit")
        full_cmd = argv
        if self.config.memory_limit_mb > 0:
            if not prlimit:
                raise RuntimeError("prlimit_unavailable")
            mem_bytes = self.config.memory_limit_mb * 1024 * 1024
            full_cmd = [
                prlimit, f"--as={mem_bytes}",
                f"--fsize={max(65536, self.config.max_output_bytes * 2)}",
                "--core=0", "--", *argv,
            ]
        stdout_path = cwd / "stdout.bin"
        stderr_path = cwd / "stderr.bin"
        with stdout_path.open("xb") as out_fh, stderr_path.open("xb") as err_fh:
            proc = subprocess.Popen(
                full_cmd, stdin=subprocess.PIPE, stdout=out_fh, stderr=err_fh,
                cwd=str(cwd), env=env, start_new_session=True,
            )
            try:
                proc.communicate(input=stdin_bytes, timeout=self.config.timeout_s)
            finally:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        return proc.returncode, _read_bounded(stdout_path, self.config.max_output_bytes), stderr_path.read_bytes()[:4096]

    def run_bundle(
        self,
        bundle: EvidenceBundle,
        *,
        targets: tuple[str, ...] = ("value",),
    ) -> EngineResult:
        start = time.monotonic_ns()
        disabled_reason = self.config.validate_for(self.route)
        if disabled_reason is not None:
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "DISABLED",
                gaps=(disabled_reason,),
            )
        if self.calls_used >= self.config.max_calls_per_run:
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "QUOTA_EXCEEDED",
                gaps=("cli_quota_exceeded",),
            )
        binary = self._resolve_binary()
        if binary is None:
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "ENGINE_UNAVAILABLE",
                gaps=(f"{self.route}_binary_not_found",),
            )

        self.calls_used += 1
        packet = bundle.to_provider_packet(targets)
        schema_doc = target_schema(targets)
        task_payload = {
            "instruction": packet.instruction(),
            "image_path": "evidence.png",
            "bundle_id": bundle.bundle_id,
            "address": bundle.address,
            "dpi": bundle.dpi,
        }

        try:
            with Scratch() as folder:
                root = Path(folder)
                in_dir = root / "in"
                out_dir = root / "out"
                in_dir.mkdir(mode=0o700)
                out_dir.mkdir(mode=0o700)
                image_path = in_dir / "evidence.png"
                image_path.write_bytes(bundle.png_bytes)
                schema_path = in_dir / "schema.json"
                schema_path.write_text(json.dumps(schema_doc, ensure_ascii=False), encoding="utf-8")
                task_path = in_dir / "task.json"
                task_path.write_text(json.dumps(task_payload, ensure_ascii=False), encoding="utf-8")
                out_path = out_dir / "result.json"

                argv, stdin_bytes = self._build_command(
                    binary,
                    task_path=task_path,
                    schema_path=schema_path,
                    image_path=image_path,
                    out_path=out_path,
                    work_dir=root,
                    targets=targets,
                )
                rc, stdout, stderr = self._run_subprocess(argv, stdin_bytes, root, self._prepare_env(root, binary))
                elapsed = (time.monotonic_ns() - start) // 1_000_000
                if rc != 0:
                    return EngineResult(
                        self.spec.engine_id, self.spec.version, "CLI_ERROR",
                        gaps=(f"{self.route}_exit_{rc}",),
                        observations=({
                            "route": self.route, "model": self.config.model,
                            "max_retries": self.max_retries, "unit": "launch", "usage": 1,
                            "latency_ms": elapsed, "bundle_id": bundle.bundle_id,
                            "png_sha": bundle.png_sha,
                            "stderr_excerpt": stderr.decode("utf-8", errors="replace")[:256],
                        },),
                        elapsed_ms=elapsed,
                    )
                parsed, reported_model = self._parse_output(stdout, out_path, targets)
        except subprocess.TimeoutExpired:
            elapsed = (time.monotonic_ns() - start) // 1_000_000
            return EngineResult(
                self.spec.engine_id, self.spec.version, "TIMEOUT",
                gaps=(f"{self.route}_timeout",),
                observations=({
                    "route": self.route, "model": self.config.model,
                    "max_retries": self.max_retries, "unit": "launch", "usage": 1,
                    "latency_ms": elapsed, "bundle_id": bundle.bundle_id, "png_sha": bundle.png_sha,
                },),
                elapsed_ms=elapsed,
            )
        except RuntimeError as exc:
            elapsed = (time.monotonic_ns() - start) // 1_000_000
            if str(exc) == "prlimit_unavailable":
                return EngineResult(self.spec.engine_id, self.spec.version, "ENGINE_UNAVAILABLE", gaps=("prlimit_unavailable",), elapsed_ms=elapsed)
            return EngineResult(self.spec.engine_id, self.spec.version, "INVALID_OUTPUT", gaps=(f"{self.route}_invalid_output:{type(exc).__name__}",), elapsed_ms=elapsed)
        except Exception as exc:
            elapsed = (time.monotonic_ns() - start) // 1_000_000
            return EngineResult(
                self.spec.engine_id, self.spec.version, "INVALID_OUTPUT",
                gaps=(f"{self.route}_invalid_output:{type(exc).__name__}",),
                observations=({
                    "route": self.route, "model": self.config.model,
                    "max_retries": self.max_retries, "unit": "launch", "usage": 1,
                    "latency_ms": elapsed, "bundle_id": bundle.bundle_id, "png_sha": bundle.png_sha,
                },),
                elapsed_ms=elapsed,
            )

        obs = {
            "route": self.route, "model": self.config.model,
            "requested_model": self.config.model, "reported_model": reported_model,
            "model_verified": reported_model == self.config.model if reported_model else False,
            "model_identity_source": "reported" if reported_model else "cli_arg_only",
            "max_retries": self.max_retries, "unit": "launch", "usage": 1,
            "latency_ms": elapsed, "bundle_id": bundle.bundle_id,
            "png_sha": bundle.png_sha, "address": bundle.address, "answer": parsed,
        }
        if reported_model is not None and self.config.verify_model_identity and reported_model != self.config.model:
            return EngineResult(
                self.spec.engine_id, self.spec.version, "MODEL_MISMATCH",
                gaps=("model_identity_mismatch",), observations=(obs,), elapsed_ms=elapsed,
            )
        if reported_model is None and self.config.require_reported_model:
            return EngineResult(
                self.spec.engine_id, self.spec.version, "MODEL_UNVERIFIED",
                gaps=("model_identity_unreported",), observations=(obs,), elapsed_ms=elapsed,
            )
        return EngineResult(
            self.spec.engine_id, self.spec.version, "OK",
            observations=(obs,), confidence=0.0, elapsed_ms=elapsed,
        )

    def run(self, request: EngineRequest) -> EngineResult:
        bundle = _extract_bundle(request)
        if bundle is None:
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "INVALID_REQUEST",
                gaps=("missing_evidence_bundle",),
            )
        targets = tuple(request.metadata.get("targets") or ("value",))
        return self.run_bundle(bundle, targets=targets)


class AgyDirectAdapter(DirectCliAdapter):
    """Direct Antigravity CLI (AGY) adapter without AgentHub."""

    route = "agy"

    def _build_command(
        self,
        binary: str,
        *,
        task_path: Path,
        schema_path: Path,
        image_path: Path,
        out_path: Path,
        work_dir: Path,
        targets: tuple[str, ...] = ("value",),
    ) -> tuple[list[str], bytes]:
        timeout_arg = f"{max(1, int(self.config.timeout_s))}s"
        fields = ", ".join(targets)
        argv = [
            binary,
            "-p",
            f"Read image {image_path} (optional OCR hints in {task_path}). "
            f"Return the verbatim text visible in the image for schema field(s) {fields} matching {schema_path}. "
            "Put ONLY the raw visible text string in each field value, never a JSON object or metadata.",
            "--model",
            self.config.model,
            "--mode",
            "plan",
            "--sandbox",
            "--no-server",
            "--disable-slash-commands",
            "--print-timeout",
            timeout_arg,
            "--output-format",
            "json",
            "--json-schema",
            str(schema_path),
            "--add-dir",
            str(task_path.parent),
            *self.config.extra_args,
        ]
        return argv, b""

    def _parse_output(
        self, stdout: bytes, out_path: Path, targets: tuple[str, ...]
    ) -> tuple[dict[str, Any], str | None]:
        event = json.loads(stdout.decode("utf-8"))
        if not isinstance(event, dict) or event.get("status") != "SUCCESS":
            raise ValueError("agy_status_not_success")
        if event.get("error") or event.get("timeout"):
            raise ValueError("agy_error_or_timeout")
        structured = event.get("structured_output")
        if not isinstance(structured, dict) or set(structured.keys()) != set(targets):
            raise ValueError("agy_schema_mismatch")
        for val in structured.values():
            if val is not None and not isinstance(val, str):
                raise ValueError("agy_value_type")
        usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
        raw_model = event.get("model") or event.get("model_id") or usage.get("model")
        reported = raw_model if isinstance(raw_model, str) and raw_model.strip() else None
        return structured, reported


class CodexDirectAdapter(DirectCliAdapter):
    """Direct Codex CLI adapter without AgentHub."""

    route = "codex"

    def _build_command(
        self,
        binary: str,
        *,
        task_path: Path,
        schema_path: Path,
        image_path: Path,
        out_path: Path,
        work_dir: Path,
        targets: tuple[str, ...] = ("value",),
    ) -> tuple[list[str], bytes]:
        argv = [
            binary,
            "exec",
            "--ephemeral",
            "--ignore-user-config",
            "--no-read-memories",
            "--no-subagents",
            "--web-search",
            "disabled",
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "--model",
            self.config.model,
            "--json",
            "--output-schema",
            str(schema_path),
            "-o",
            str(out_path),
            "--image",
            str(image_path),
            *self.config.extra_args,
            "-",
        ]
        return argv, task_path.read_bytes()

    def _parse_output(
        self, stdout: bytes, out_path: Path, targets: tuple[str, ...]
    ) -> tuple[dict[str, Any], str | None]:
        reported: str | None = None
        events = [json.loads(ln) for ln in stdout.decode("utf-8").splitlines() if ln.strip()]
        if events:
            if not any(isinstance(e, dict) and e.get("type") == "turn.completed" for e in events):
                raise ValueError("codex_turn_incomplete")
            for ev in events:
                if isinstance(ev, dict):
                    if ev.get("type") in ("turn.failed", "error"):
                        raise ValueError("codex_event_error")
                    raw_model = ev.get("model") or ev.get("model_id")
                    if reported is None and isinstance(raw_model, str) and raw_model.strip():
                        reported = raw_model
        raw_file = _read_bounded(out_path, self.config.max_output_bytes)
        parsed = json.loads(raw_file.decode("utf-8"))
        if not isinstance(parsed, dict) or set(parsed.keys()) != set(targets):
            raise ValueError("codex_schema_mismatch")
        for val in parsed.values():
            if val is not None and not isinstance(val, str):
                raise ValueError("codex_value_type")
        return parsed, reported
