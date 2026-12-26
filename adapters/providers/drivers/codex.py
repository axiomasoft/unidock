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


def _strip_code_fence(text: str) -> str:
    s = text.strip()
    if s.startswith("```") and s.endswith("```"):
        lines = s.splitlines()
        if len(lines) >= 3:
            return "\n".join(lines[1:-1]).strip()
    return s


def _parse_codex_events(stdout: bytes) -> tuple[list[dict[str, Any]], bool]:
    """Parse Codex JSONL stream while ignoring non-JSON diagnostic noise lines."""
    events: list[dict[str, Any]] = []
    saw_non_empty = False
    for raw_ln in stdout.decode("utf-8", errors="replace").splitlines():
        line = raw_ln.strip()
        if not line:
            continue
        saw_non_empty = True
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events, saw_non_empty


def _extract_error_msg(ev: Mapping[str, Any]) -> str:
    err = ev.get("error")
    if isinstance(err, Mapping) and err.get("message"):
        return str(err["message"])
    if ev.get("message"):
        return str(ev["message"])
    item = ev.get("item")
    if isinstance(item, Mapping) and item.get("message"):
        return str(item["message"])
    return ""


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
        last_agent_text: str | None = None
        last_error: str = ""
        events, saw_non_empty = _parse_codex_events(stdout)

        if events:
            turn_completed = False
            for ev in events:
                ev_type = ev.get("type")
                if ev_type == "turn.failed":
                    msg = _extract_error_msg(ev) or "failed"
                    raise ValueError(f"codex_turn_failed:{msg[:160]}")
                if ev_type == "error":
                    last_error = _extract_error_msg(ev) or last_error
                elif ev_type == "turn.completed":
                    turn_completed = True
                elif ev_type == "item.completed":
                    item = ev.get("item")
                    if isinstance(item, Mapping):
                        if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                            last_agent_text = item["text"]
                        elif item.get("type") == "error":
                            last_error = _extract_error_msg(ev) or last_error
                        item_model = item.get("model") or item.get("model_id")
                        if reported is None and isinstance(item_model, str) and item_model.strip():
                            reported = item_model.strip()
                raw_model = ev.get("model") or ev.get("model_id")
                if reported is None and isinstance(raw_model, str) and raw_model.strip():
                    reported = raw_model.strip()
            if not turn_completed:
                suffix = f":{last_error[:120]}" if last_error else ""
                raise ValueError(f"codex_turn_incomplete{suffix}")

        raw_text: str | None = None
        if out_path.is_file() and not out_path.is_symlink():
            raw_file = read_bounded(out_path, profile.input_limits.max_output_bytes)
            candidate = raw_file.decode("utf-8").strip()
            if candidate:
                raw_text = candidate
        if raw_text is None and last_agent_text is not None and last_agent_text.strip():
            raw_text = last_agent_text.strip()
        if raw_text is None:
            if saw_non_empty and not events:
                raise ValueError("codex_malformed_stdout")
            raise ValueError("invalid_output_file")

        decoded = json.loads(_strip_code_fence(raw_text))
        if task_spec.response_mode in ("json_schema", "observation_first"):
            decoded = strip_null_optionals(decoded, schema_doc)
        elif task_spec.response_mode == "targets" and isinstance(decoded, dict):
            decoded = {k: _unwrap_scalar_json(v) for k, v in decoded.items()}
        parsed = validate_driver_output(decoded, task_spec, schema_doc, targets)
        return parsed, reported
