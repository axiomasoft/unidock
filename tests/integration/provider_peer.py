"""In-memory provider double with deterministic fault injection for integration tests."""

import base64
import zlib

from adapters.providers.protocol import encode, sha

from .layers import inspect_wire
from .provider_fixtures import cli


class Peer:
    def __init__(self, p, packet, work, authority, fault=None):
        self.p = p
        self.packet = packet
        self.work = work
        self.authority = authority
        self.fault = fault
        self.files = {}
        self.calls = 0

    def upload(self, key, data):
        assert key not in self.files
        self.files[key] = data
        if self.fault == "upload_lost":
            raise ConnectionError
        return {"sha": sha(data), "id": key}

    def delete(self, key):
        del self.files[key]
        return key

    def call(self, key, body):
        self.calls += 1
        if self.fault in ("lost", "timeout", "cancel"):
            raise {
                "lost": ConnectionError,
                "timeout": TimeoutError,
                "cancel": InterruptedError,
            }[self.fault]
        if self.fault == "revoked":
            self.authority.live = False
        route = self.p.route
        if route == "responses":
            assert body["store"] is False
            parts = body["input"][0]["content"]
            png = (
                base64.b64decode(parts[1]["image_url"].split(",")[1])
                if self.packet.png
                else b""
            )
        elif route in ("anthropic", "compatible"):
            item = body["messages"][0]["content"][1]
            png = base64.b64decode(
                item["source"]["data"]
                if route == "anthropic"
                else item["image_url"]["url"].split(",")[1]
            )
        elif route == "gemini":
            item = body["contents"][0]["parts"][1]
            png = base64.b64decode(item["inline_data"]["data"])
        elif route.startswith("hub-"):
            assert (
                body["target"]["failover_policy"] == "none"
                and not body["allow_paid_fallback"]
            )
            assert body["max_repair_turns"] == 0 and "session_id" not in body
            png = self.files[body["attachments"][0]["file_id"]]
        else:
            png = self.packet.png
        payload = dict(
            model=self.p.model,
            account=self.p.account,
            revision=self.p.revision,
            physical=1,
            usage=1,
            unit=self.p.unit,
            request_sha=sha(body),
            image_sha=sha(png) if png else None,
        )
        value = str(zlib.decompress(png[41:-16])[1]) if png else None
        if route == "responses" and not png:
            value = inspect_wire(body)
        text = encode({t: value for t in self.packet.targets}).decode()
        if route == "responses":
            payload.update(
                status="completed",
                output=[
                    dict(type="message", content=[dict(type="output_text", text=text)])
                ],
            )
        elif route == "compatible":
            payload.update(
                choices=[dict(finish_reason="stop", message=dict(content=text))]
            )
        elif route == "anthropic":
            payload.update(
                stop_reason="end_turn", content=[dict(type="text", text=text)]
            )
        elif route == "gemini":
            payload.update(
                candidates=[
                    dict(finishReason="STOP", content=dict(parts=[dict(text=text)]))
                ]
            )
        elif route.startswith("hub-"):
            payload.update(
                status="succeeded",
                attempts=1,
                recovered=False,
                result=text,
                raw_sha=sha(text.encode()),
            )
        else:
            payload.update(cli(body, png, self.work))
        if self.fault == "early_error":
            payload["stdout"] = (
                '{"type":"item.completed","item":{"type":"error"}}\n'
                + payload["stdout"]
            )
        if self.fault == "truncated":
            return encode(payload)[:-5]
        for field, bad in {
            "model": "substitute",
            "account": "other",
            "revision": "changed",
            "image_sha": None,
            "usage": None,
            "physical": 2,
            "range_ok": False,
            "recovered": True,
            "fresh_regular_file": False,
            "status": "incomplete",
            "tool": "view_file",
            "request_sha": "changed",
        }.items():
            if self.fault == field:
                payload[field] = bad
        if self.fault == "unreported":
            payload["model"] = None
        return encode(payload)
