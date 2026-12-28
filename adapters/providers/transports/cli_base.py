"""Base class and config for isolated direct CLI adapters (AGY / Codex)."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.ocr.engines.registry import EngineRequest, EngineResult, EngineSpec, EngineTier
from adapters.providers.drivers.agy import _AGY_AUTH_RELPATHS
from adapters.providers.drivers.base import (
    minimal_env as _minimal_env,
)
from adapters.providers.drivers.base import (
    read_bounded as _read_bounded,
)
from adapters.providers.drivers.base import (
    read_stderr_excerpt,
    stage_auth_files,
)
from adapters.providers.models import validate_extra_args
from adapters.providers.protocol import (
    assert_no_forbidden_keys,
    observation_first_batch_schema,
)
from adapters.providers.protocol import (
    schema as target_schema,
)
from ops.scratch import Scratch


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
    effort: str | None = None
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
        if self.binary_path is not None and Path(self.binary_path).is_symlink():
            return "unsafe_binary_path"
        if not validate_extra_args(route, self.extra_args):
            return "unsafe_extra_args"
        return None


def _extract_bundle(request: EngineRequest) -> Any:
    bundle = request.metadata.get("bundle")
    return bundle if (bundle is not None and callable(getattr(bundle, "to_provider_packet", None))) else None


def _resolve_bundle_schema(
    response_mode: str,
    targets: tuple[str, ...],
    schema_path: Path | None,
) -> dict[str, Any] | None:
    if response_mode == "json_schema":
        if schema_path is None or schema_path.is_symlink() or not schema_path.is_file():
            return None
        try:
            loaded = json.loads(schema_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return loaded if isinstance(loaded, dict) else None
    if response_mode == "observation_first":
        return observation_first_batch_schema(targets)
    return target_schema(targets)


class DirectCliAdapter:
    """Base EngineAdapter executing one bounded CLI launch per EvidenceBundle."""

    route: str = ""
    max_retries: int = 0

    def __init__(self, config: DirectCliConfig | None = None) -> None:
        self.config = config or DirectCliConfig()
        enabled = self.config.agy_enabled if self.route == "agy" else self.config.codex_enabled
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
            if p.is_symlink() or not p.is_file() or not os.access(p, os.X_OK):
                return None
            return str(p)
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
        extra_image_paths: tuple[Path, ...] = (),
        response_mode: str = "targets",
        prompt_override: str | None = None,
    ) -> tuple[list[str], bytes]:
        raise NotImplementedError

    def _parse_output(
        self,
        stdout: bytes,
        out_path: Path,
        targets: tuple[str, ...],
        *,
        response_mode: str = "targets",
        schema_doc: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        raise NotImplementedError

    def _prepare_env(self, cwd: Path, binary: str) -> dict[str, str]:
        extra_path = str(Path(binary).parent)
        env = _minimal_env(cwd, extra_path=extra_path)
        if self.config.auth_home is None:
            return env
        auth_root = Path(self.config.auth_home)
        if self.route == "agy":
            stage_auth_files(auth_root, cwd, _AGY_AUTH_RELPATHS)
            return env
        codex_home = cwd / ".codex"
        codex_home.mkdir(mode=0o700, exist_ok=True)
        stage_auth_files(auth_root, cwd, (".codex/auth.json",))
        env["CODEX_HOME"] = str(codex_home)
        return env

    def _run_subprocess(
        self,
        argv: list[str],
        stdin_bytes: bytes,
        cwd: Path,
        env: dict[str, str],
    ) -> tuple[int, bytes, bytes]:
        full_cmd = argv
        if self.config.memory_limit_mb > 0:
            prlimit = shutil.which("prlimit")
            if not prlimit:
                raise RuntimeError("prlimit_unavailable")
            mem_bytes = self.config.memory_limit_mb * 1024 * 1024
            full_cmd = [
                prlimit,
                f"--as={mem_bytes}",
                f"--fsize={max(65536, self.config.max_output_bytes * 2)}",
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
                proc.communicate(input=stdin_bytes, timeout=self.config.timeout_s)
            finally:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        return (
            proc.returncode,
            _read_bounded(stdout_path, self.config.max_output_bytes),
            read_stderr_excerpt(stderr_path),
        )

    def _base_obs(self, bundle: Any, elapsed: int) -> dict[str, Any]:
        return {
            "route": self.route,
            "model": self.config.model,
            "max_retries": self.max_retries,
            "unit": "launch",
            "usage": 1,
            "latency_ms": elapsed,
            "bundle_id": bundle.bundle_id,
            "png_sha": bundle.png_sha,
        }

    def _stage_bundle_workspace(
        self,
        root: Path,
        bundle: Any,
        schema_doc: dict[str, Any],
        task_payload: dict[str, Any],
    ) -> tuple[Path, Path, Path, tuple[Path, ...], Path]:
        in_dir = root / "in"
        out_dir = root / "out"
        in_dir.mkdir(mode=0o700)
        out_dir.mkdir(mode=0o700)
        image_path = in_dir / "evidence.png"
        image_path.write_bytes(bundle.png_bytes)
        extra_paths: list[Path] = []
        for idx, raw_extra in enumerate(bundle.extra_pngs, 1):
            ep = in_dir / f"evidence_{idx}.png"
            ep.write_bytes(raw_extra)
            extra_paths.append(ep)
        staged_schema = in_dir / "schema.json"
        staged_schema.write_text(json.dumps(schema_doc, ensure_ascii=False), encoding="utf-8")
        task_path = in_dir / "task.json"
        task_path.write_text(json.dumps(task_payload, ensure_ascii=False), encoding="utf-8")
        return task_path, staged_schema, image_path, tuple(extra_paths), out_dir / "result.json"

    def _finalize_bundle_result(
        self,
        bundle: Any,
        parsed: dict[str, Any],
        reported_model: str | None,
        elapsed: int,
    ) -> EngineResult:
        obs = {
            **self._base_obs(bundle, elapsed),
            "requested_model": self.config.model,
            "reported_model": reported_model,
            "model_verified": reported_model == self.config.model if reported_model else False,
            "model_identity_source": "reported" if reported_model else "cli_arg_only",
            "address": bundle.address,
            "answer": parsed,
        }
        if reported_model is not None and self.config.verify_model_identity and reported_model != self.config.model:
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "MODEL_MISMATCH",
                gaps=("model_identity_mismatch",),
                observations=(obs,),
                elapsed_ms=elapsed,
            )
        if reported_model is None and self.config.require_reported_model:
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "MODEL_UNVERIFIED",
                gaps=("model_identity_unreported",),
                observations=(obs,),
                elapsed_ms=elapsed,
            )
        return EngineResult(
            self.spec.engine_id,
            self.spec.version,
            "OK",
            observations=(obs,),
            confidence=0.0,
            elapsed_ms=elapsed,
        )

    def run_bundle(
        self,
        bundle: Any,
        *,
        targets: tuple[str, ...] = ("value",),
        response_mode: str = "targets",
        schema_path: Path | None = None,
        prompt_override: str | None = None,
    ) -> EngineResult:
        start = time.monotonic_ns()
        disabled_reason = self.config.validate_for(self.route)
        if disabled_reason is not None:
            return EngineResult(self.spec.engine_id, self.spec.version, "DISABLED", gaps=(disabled_reason,))
        if self.calls_used >= self.config.max_calls_per_run:
            return EngineResult(self.spec.engine_id, self.spec.version, "QUOTA_EXCEEDED", gaps=("cli_quota_exceeded",))
        binary = self._resolve_binary()
        if binary is None:
            return EngineResult(
                self.spec.engine_id, self.spec.version, "ENGINE_UNAVAILABLE", gaps=(f"{self.route}_binary_not_found",)
            )
        schema_doc = _resolve_bundle_schema(response_mode, targets, schema_path)
        if schema_doc is None:
            return EngineResult(
                self.spec.engine_id, self.spec.version, "INVALID_REQUEST", gaps=("invalid_json_schema",)
            )

        self.calls_used += 1
        instruction = (
            prompt_override
            if (response_mode == "json_schema" and prompt_override)
            else bundle.to_provider_packet(targets, response_mode=response_mode).instruction()
        )
        task_payload = {
            "instruction": instruction,
            "image_path": "evidence.png",
            "extra_images": [f"evidence_{i}.png" for i in range(1, len(bundle.extra_pngs) + 1)],
            "bundle_id": bundle.bundle_id,
            "address": bundle.address,
            "dpi": bundle.dpi,
            "packing_mode": bundle.packing_mode,
            "blind_pixels_only": True,
            "max_retries": 0,
        }
        assert_no_forbidden_keys(task_payload)
        try:
            with Scratch() as folder:
                root = Path(folder)
                task_path, staged_schema, img_path, extra_paths, out_path = self._stage_bundle_workspace(
                    root, bundle, schema_doc, task_payload
                )
                argv, stdin_bytes = self._build_command(
                    binary,
                    task_path=task_path,
                    schema_path=staged_schema,
                    image_path=img_path,
                    out_path=out_path,
                    work_dir=root,
                    targets=targets,
                    extra_image_paths=extra_paths,
                    response_mode=response_mode,
                    prompt_override=prompt_override,
                )
                rc, stdout, stderr = self._run_subprocess(argv, stdin_bytes, root, self._prepare_env(root, binary))
                elapsed = (time.monotonic_ns() - start) // 1_000_000
                if rc != 0:
                    obs = {
                        **self._base_obs(bundle, elapsed),
                        "stderr_excerpt": stderr.decode("utf-8", errors="replace")[:256],
                    }
                    return EngineResult(
                        self.spec.engine_id,
                        self.spec.version,
                        "CLI_ERROR",
                        gaps=(f"{self.route}_exit_{rc}",),
                        observations=(obs,),
                        elapsed_ms=elapsed,
                    )
                parsed, reported_model = self._parse_output(
                    stdout, out_path, targets, response_mode=response_mode, schema_doc=schema_doc
                )
        except subprocess.TimeoutExpired:
            elapsed = (time.monotonic_ns() - start) // 1_000_000
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "TIMEOUT",
                gaps=(f"{self.route}_timeout",),
                observations=(self._base_obs(bundle, elapsed),),
                elapsed_ms=elapsed,
            )
        except Exception as exc:
            elapsed = (time.monotonic_ns() - start) // 1_000_000
            if isinstance(exc, RuntimeError) and str(exc) == "prlimit_unavailable":
                return EngineResult(
                    self.spec.engine_id,
                    self.spec.version,
                    "ENGINE_UNAVAILABLE",
                    gaps=("prlimit_unavailable",),
                    elapsed_ms=elapsed,
                )
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "INVALID_OUTPUT",
                gaps=(f"{self.route}_invalid_output:{type(exc).__name__}",),
                observations=(self._base_obs(bundle, elapsed),),
                elapsed_ms=elapsed,
            )
        return self._finalize_bundle_result(bundle, parsed, reported_model, elapsed)

    def run(self, request: EngineRequest) -> EngineResult:
        bundle = _extract_bundle(request)
        if bundle is None:
            return EngineResult(
                self.spec.engine_id, self.spec.version, "INVALID_REQUEST", gaps=("missing_evidence_bundle",)
            )
        targets = tuple(request.metadata.get("targets") or ("value",))
        return self.run_bundle(bundle, targets=targets)
