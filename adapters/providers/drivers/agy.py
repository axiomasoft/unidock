"""Isolated Antigravity CLI (AGY) driver with --model and --effort support."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
from typing import Any

from adapters.providers.drivers.base import CliDriverBase, minimal_env, validate_driver_output
from adapters.providers.models import AgentProfile
from adapters.providers.tasks import TaskSpec


def _unwrap_scalar_json(val: Any) -> Any:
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


class AgyDriver(CliDriverBase):
    """Unified Antigravity CLI driver (sandbox, plan mode, no-server, max_retries=0)."""

    driver_id = "agy"

    def _prepare_env(self, cwd: Path, binary: str, profile: AgentProfile) -> dict[str, str]:
        extra = str(Path(binary).parent)
        home = Path(profile.auth_home) if profile.auth_home else cwd
        return minimal_env(home, extra_path=extra)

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
        del out_path, work_dir
        timeout_arg = f"{max(1, int(profile.timeout_s))}s"
        media_refs = [str(p) for p in (*image_paths, *([pdf_path] if pdf_path is not None else []))]
        if media_refs:
            header = f"Inspect file(s) {', '.join(media_refs)}. "
        else:
            header = ""
        field_hint = f" Target field(s): {', '.join(targets)}." if response_mode != "json_schema" else ""
        prompt = f"{header}{rendered_prompt}{field_hint} Return JSON strictly conforming to {schema_path}."
        argv = [binary, "-p", prompt]
        if profile.model and profile.model != "default":
            argv.extend(["--model", profile.model])
        if profile.effort:
            argv.extend(["--effort", profile.effort])
        argv.extend([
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
            *profile.extra_args,
        ])
        return argv, b""

    def _parse_output(
        self,
        stdout: bytes,
        out_path: Path,
        profile: AgentProfile,
        task_spec: TaskSpec,
        schema_doc: Mapping[str, Any],
        targets: tuple[str, ...],
    ) -> tuple[dict[str, Any], str | None]:
        del out_path, profile
        event = json.loads(stdout.decode("utf-8"))
        if not isinstance(event, dict) or event.get("status") != "SUCCESS":
            raise ValueError("agy_status_not_success")
        if event.get("error") or event.get("timeout"):
            raise ValueError("agy_error_or_timeout")
        raw_struct = event.get("structured_output")
        if raw_struct is None and task_spec.response_mode == "json_schema":
            resp = event.get("response")
            if isinstance(resp, str) and resp.strip():
                raw_struct = json.loads(resp)
        if task_spec.response_mode == "targets" and isinstance(raw_struct, dict):
            raw_struct = {k: _unwrap_scalar_json(v) for k, v in raw_struct.items()}
        parsed = validate_driver_output(raw_struct, task_spec, schema_doc, targets)
        usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
        raw_model = event.get("model") or event.get("model_id") or usage.get("model")
        reported = raw_model if isinstance(raw_model, str) and raw_model.strip() else None
        return parsed, reported
