"""Synthetic transport control. Mirrors an OCR hypothesis. No language model runs."""

import base64
import secrets
import sqlite3
import time
from contextlib import closing

from adapters.providers.attempt import Ledger, execute
from adapters.providers.protocol import Packet
from adapters.wire import encode, require, sha
from tests.integration.providers import Authority, profile


class Echo:
    def __init__(self, p, packet, proposal):
        self.p = p
        self.packet = packet
        self.proposal = proposal

    def call(self, key, body):
        content = body["input"][0]["content"]
        require(
            body["store"] is False
            and base64.b64decode(content[1]["image_url"].split(",")[1])
            == self.packet.png,
            "wire",
        )
        return encode(
            {
                "model": self.p.model,
                "account": self.p.account,
                "revision": self.p.revision,
                "physical": 1,
                "usage": 1,
                "unit": self.p.unit,
                "request_sha": sha(body),
                "image_sha": sha(self.packet.png),
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": encode({"line": self.proposal}).decode(),
                            }
                        ],
                    }
                ],
            }
        )


def controls(root, packets):
    start = time.monotonic()
    cpu = time.process_time()
    p = profile("responses")
    pin = secrets.token_bytes(32)
    ledger = Ledger(root / "attempts")
    results = {}
    with (
        closing(ledger.db),
        closing(sqlite3.connect(root / "peer", isolation_level=None)) as journal,
    ):
        journal.execute(
            "CREATE TABLE effects(id,op,slot,proof UNIQUE,nonce UNIQUE,PRIMARY KEY(id,op,slot))"
        )
        for key, (png, value) in packets.items():
            packet = Packet(
                ("line",),
                (),
                "Synthetic control: repeat the candidate " + str(value),
                png,
            )
            authority = Authority(pin)
            authority.bind(p, packet, ())
            answer = execute(
                p,
                packet,
                sha(["echo", key]),
                ledger,
                journal,
                authority,
                pin,
                Echo(p, packet, value),
            )
            require(answer == {"line": value}, "mock response")
            results[key] = value
    return {
        "adapter": "responses",
        "model": None,
        "mock": "echo_ocr",
        "packets": len(results),
        "external": 0,
        "bytes": sum(len(p[0]) for p in packets.values()),
        "cpu_s": round(time.process_time() - cpu, 4),
        "wall_s": round(time.monotonic() - start, 4),
        "paid_usd8": 0,
        "real_price": None,
    }
