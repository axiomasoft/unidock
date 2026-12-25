"""Direct configurable CLI adapters for Antigravity CLI (AGY) and Codex CLI.

No broker/AgentHub. Disabled by default; requires explicit opt-in config and feeds
only a bounded EvidenceBundle inside an isolated local Scratch() directory.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from adapters.providers.transports.cli_base import (
    DirectCliAdapter,
    DirectCliConfig,
    _read_bounded,
)

__all__ = [
    "AgyDirectAdapter",
    "CodexDirectAdapter",
    "DirectCliAdapter",
    "DirectCliConfig",
]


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
