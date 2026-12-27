"""CLI (Codex, AGY) and async Hub wire codecs for simulation and contract checks."""

from __future__ import annotations

from typing import Any

from adapters.wire import require, sha, strict


class Codex:
    """Codex CLI wire codec (ephemeral, read-only sandbox, strict output schema)."""

    codec_id = "codex"
    path = ""

    def prepare(self, model: str, packet: Any, files: Any = ()) -> dict[str, Any]:
        require(not packet.pdf and not files, "unsupported")
        argv = [
            "codex",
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
            model,
            "--json",
            "--output-schema",
            "/in/schema.json",
            "-o",
            "/out/result.json",
        ]
        imgs = packet.all_images()
        for idx in range(len(imgs)):
            argv.extend(["--image", f"/in/{idx + 1:03d}.png"])
        return dict(argv=argv + ["-"], stdin=packet.instruction(), schema=packet.active_schema())

    def parse(self, body: dict[str, Any]) -> Any:
        events = [strict(line) for line in body["stdout"].splitlines()]
        require(
            body["exit"] == 0
            and [e["type"] for e in events] == ["thread.started", "turn.started", "item.completed", "turn.completed"],
            "sequence",
        )
        item = events[2]["item"]
        require(
            item["type"] == "agent_message" and item["text"] == body["file"] and body["fresh_regular_file"] is True,
            "final file",
        )
        return strict(body["file"])


class Agy:
    """AGY CLI wire codec (plan mode, sandbox, no-server, strict JSON schema)."""

    codec_id = "agy"
    path = ""

    def prepare(self, model: str, packet: Any, files: Any = ()) -> dict[str, Any]:
        require(not packet.pdf and not files, "unsupported")
        argv = [
            "agy",
            "-p",
            "Read only the assigned packet in /in/task.json",
            "--model",
            model,
            "--mode",
            "plan",
            "--sandbox",
            "--no-server",
            "--disable-slash-commands",
            "--print-timeout",
            "120s",
            "--output-format",
            "json",
            "--json-schema",
            "/in/schema.json",
            "--add-dir",
            "/in",
        ]
        return dict(argv=argv, task=packet.instruction(), schema=packet.active_schema())

    def parse(self, body: dict[str, Any]) -> Any:
        event = strict(body["stdout"])
        require(
            body["exit"] == 0
            and event["status"] == "SUCCESS"
            and not event.get("error")
            and not event.get("timeout")
            and body["tool"] == "read_file"
            and body["range_ok"],
            "tool",
        )
        return event["structured_output"]


class Hub:
    """Async broker/hub wire codec (max_repair_turns=0, allow_paid_fallback=False)."""

    codec_id = "hub"
    path = "/v1/jobs"
    checks = {"image_delivery", "strict_json", "physical_log", "billing_ttl", "idempotency"}

    def prepare(self, model: str, packet: Any, files: Any = ()) -> dict[str, Any]:
        require(
            not packet.pdf and len(files) == int(bool(packet.png)) and len(set(files)) == len(files),
            "roles",
        )
        return dict(
            execution_mode="async",
            messages=[dict(role="user", content=packet.instruction())],
            attachments=[dict(file_id=f, role="document") for f in files],
            target=dict(account_id="synthetic", model=model, failover_policy="none"),
            response_format=dict(
                type="json_schema",
                json_schema=dict(
                    name="targets",
                    strict=True,
                    require_native_schema=True,
                    schema=packet.active_schema(),
                ),
            ),
            max_repair_turns=0,
            allow_paid_fallback=False,
        )

    def parse(self, body: dict[str, Any]) -> Any:
        require(
            body["status"] == "succeeded"
            and body["recovered"] is False
            and body["attempts"] == 1
            and body["raw_sha"] == sha(body["result"].encode()),
            "hub",
        )
        return strict(body["result"])


__all__ = ["Agy", "Codex", "Hub"]
