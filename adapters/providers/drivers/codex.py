"""Isolated Codex CLI driver with --model, --effort, and strict schema projection."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
from typing import Any

from adapters.providers.drivers.base import CliDriverBase, minimal_env, read_bounded, validate_driver_output
from adapters.providers.models import AgentProfile
from adapters.providers.schemas import project_strict_openai_schema, strip_null_optionals
from adapters.providers.tasks import TaskSpec


class CodexDriver(CliDriverBase):
    """Unified Codex CLI driver (read-only sandbox, ephemeral, strict output schema, max_retries=0)."""

    driver_id = "codex"

    def _prepare_env(self, cwd: Path, binary: str, profile: AgentProfile) -> dict[str, str]:
        extra = str(Path(binary).parent)
        env = minimal_env(cwd, extra_path=extra)
        if profile.auth_home:
            auth_root = Path(profile.auth_home)
            codex_home = cwd / ".codex"
            codex_home.mkdir(mode=0o700, exist_ok=True)
            src_auth = auth_root / ".codex" / "auth.json"
            if src_auth.is_file() and not src_auth.is_symlink():
                dst_auth = codex_home / "auth.json"
                dst_auth.write_bytes(src_auth.read_bytes())
                dst_auth.chmod(0o600)
            env["CODEX_HOME"] = str(codex_home)
        return env

    def _prepare_schema(self, schema_doc: Mapping[str, Any]) -> dict[str, Any]:
        return project_strict_openai_schema(schema_doc)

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
        del pdf_path, work_dir, targets, response_mode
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
        ]
        if profile.model and profile.model != "default":
            argv.extend(["--model", profile.model])
        if profile.effort:
            argv.extend(["--effort", profile.effort])
        argv.extend([
            "--json",
            "--output-schema",
            str(schema_path),
            "-o",
            str(out_path),
        ])
        for img_path in image_paths:
            argv.extend(["--image", str(img_path)])
        argv.extend([*profile.extra_args, "-"])
        stdin_payload = task_path.read_bytes() if task_path.is_file() else rendered_prompt.encode("utf-8")
        return argv, stdin_payload

    def _parse_output(
        self,
        stdout: bytes,
        out_path: Path,
        profile: AgentProfile,
        task_spec: TaskSpec,
        schema_doc: Mapping[str, Any],
        targets: tuple[str, ...],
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
        raw_file = read_bounded(out_path, profile.input_limits.max_output_bytes)
        decoded = json.loads(raw_file.decode("utf-8"))
        if task_spec.response_mode == "json_schema":
            decoded = strip_null_optionals(decoded, schema_doc)
        parsed = validate_driver_output(decoded, task_spec, schema_doc, targets)
        return parsed, reported
