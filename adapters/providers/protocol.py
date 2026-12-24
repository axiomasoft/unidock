"""Pure wire codecs. No credentials, policy decisions, model selection or I/O."""

import base64
from dataclasses import dataclass

from adapters.wire import encode, require, sha, strict


def schema(targets):
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(targets),
        "properties": {k: {"type": ["string", "null"]} for k in targets},
    }


@dataclass(frozen=True)
class Packet:
    targets: tuple[str, ...]
    context: tuple[str, ...]
    text: str
    png: bytes = b""
    pdf: bytes = b""

    def instruction(self):
        require(
            self.targets
            and len(self.targets) <= 32
            and len(set(self.targets + self.context))
            == len(self.targets + self.context),
            "targets",
        )
        return encode(
            dict(targets=self.targets, context=self.context, text=self.text)
        ).decode()

    def validate(self, answer):
        require(type(answer) is dict and set(answer) == set(self.targets), "coverage")
        require(
            all(
                v is None or type(v) is str and 0 < len(v) <= 1024
                for v in answer.values()
            ),
            "lexeme",
        )
        return answer


def b64(body):
    return base64.b64encode(body).decode()


class Responses:
    path = "/v1/responses"

    def prepare(self, model, packet, files=()):
        content = [dict(type="input_text", text=packet.instruction())]
        if packet.png:
            content.append(
                dict(
                    type="input_image",
                    detail="high",
                    image_url="data:image/png;base64," + b64(packet.png),
                )
            )
        if packet.pdf and not files:
            content.append(
                dict(
                    type="input_file",
                    filename="001.pdf",
                    file_data="data:application/pdf;base64," + b64(packet.pdf),
                )
            )
        content.extend(dict(type="input_file", file_id=f) for f in files)
        return dict(
            model=model,
            store=False,
            max_output_tokens=1200,
            input=[dict(role="user", content=content)],
            text=dict(
                format=dict(
                    type="json_schema",
                    name="read_targets",
                    strict=True,
                    schema=schema(packet.targets),
                )
            ),
        )

    def parse(self, body):
        require(body["status"] == "completed", "incomplete")
        (msg,) = body["output"]
        (part,) = msg["content"]
        require(msg["type"] == "message" and part["type"] == "output_text", "refusal")
        return strict(part["text"])


class Compatible:
    path = "/v1/chat/completions"

    def prepare(self, model, packet, files=()):
        require(not packet.pdf and not files, "unsupported")
        parts = [dict(type="text", text=packet.instruction())]
        if packet.png:
            parts.append(
                dict(
                    type="image_url",
                    image_url={"url": "data:image/png;base64," + b64(packet.png)},
                )
            )
        return dict(
            model=model, messages=[dict(role="user", content=parts)], max_tokens=1200
        )

    def parse(self, body):
        (choice,) = body["choices"]
        require(choice["finish_reason"] == "stop", "incomplete")
        return strict(choice["message"]["content"])


class Anthropic:
    path = "/v1/messages"

    def prepare(self, model, packet, files=()):
        require(not packet.pdf and not files, "unsupported")
        parts = [dict(type="text", text=packet.instruction())]
        if packet.png:
            parts.append(
                dict(
                    type="image",
                    source=dict(
                        type="base64", media_type="image/png", data=b64(packet.png)
                    ),
                )
            )
        return dict(
            model=model, max_tokens=1200, messages=[dict(role="user", content=parts)]
        )

    def parse(self, body):
        (part,) = body["content"]
        require(
            body["stop_reason"] == "end_turn" and part["type"] == "text", "incomplete"
        )
        return strict(part["text"])


class Codex:
    def prepare(self, model, packet, files=()):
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
        if packet.png:
            argv.extend(["--image", "/in/001.png"])
        return dict(
            argv=argv + ["-"], stdin=packet.instruction(), schema=schema(packet.targets)
        )

    def parse(self, body):
        events = [strict(line) for line in body["stdout"].splitlines()]
        require(
            body["exit"] == 0
            and [e["type"] for e in events]
            == ["thread.started", "turn.started", "item.completed", "turn.completed"],
            "sequence",
        )
        item = events[2]["item"]
        require(
            item["type"] == "agent_message"
            and item["text"] == body["file"]
            and body["fresh_regular_file"] is True,
            "final file",
        )
        return strict(body["file"])


class Agy:
    def prepare(self, model, packet, files=()):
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
        return dict(argv=argv, task=packet.instruction(), schema=schema(packet.targets))

    def parse(self, body):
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
    path = "/v1/jobs"
    checks = {
        "image_delivery",
        "strict_json",
        "physical_log",
        "billing_ttl",
        "idempotency",
    }

    def prepare(self, model, packet, files=()):
        require(
            not packet.pdf
            and len(files) == int(bool(packet.png))
            and len(set(files)) == len(files),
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
                    schema=schema(packet.targets),
                ),
            ),
            max_repair_turns=0,
            allow_paid_fallback=False,
        )

    def parse(self, body):
        require(
            body["status"] == "succeeded"
            and body["recovered"] is False
            and body["attempts"] == 1
            and body["raw_sha"] == sha(body["result"].encode()),
            "hub",
        )
        return strict(body["result"])


CHANNELS = {
    "responses": Responses(),
    "compatible": Compatible(),
    "anthropic": Anthropic(),
    "codex": Codex(),
    "agy": Agy(),
    "hub-codex": Hub(),
    "hub-agy": Hub(),
}
