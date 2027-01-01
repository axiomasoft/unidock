"""Inventory and content completeness are independent, including after resume."""

import hashlib
import json
import socket
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from adapters.host.sdk import (
    AllowAllPolicyHook,
    CollectingResultConsumer,
    HostClient,
    SchemaError,
    UnixSocketTransport,
)
from adapters.host.sdk.schemas import validate_profile_reply
from adapters.host.sdk.unix_transport import _recv_frame, _send_frame
from adapters.wire import encode

SCHEMAS = Path(__file__).resolve().parents[2] / "schemas/host/v1"
RECEIPT = {"state": "accepted", "doc": "d", "rev": "r", "request_sha": "a" * 64, "replica_alive": True}
CURSOR = {"snap": "sn", "ordinal": 1, "block": 0, "index": 0, "checksum": "b" * 64}


def summary(state, readable, gaps, partial=0):
    return {"state": state, "readable_parts": readable, "gap_parts": gaps, "partial_gap_parts": partial}


def page(state, ordinal=0, expected=1, after=None, *, partial_gap=False):
    part = {
        "id": f"p{ordinal}",
        "ordinal": ordinal,
        "state": state,
        "blocks": int(state == "stored" or partial_gap),
        "reason": {"gap": "invalid_sheet", "empty": "verified_empty", "stored": None}[state],
        "name": None,
        "visibility": None,
        "format": None,
        "date1904": None,
    }
    data = {
        "state": "page",
        "space": "s",
        "rev": "r",
        "snap": "sn",
        "reader": "d" * 64,
        "inventory": "complete" if expected is not None else "partial",
        "reason": None if expected is not None else "unknown_tail",
        "expected": expected,
        "part": part,
        "items": [],
        "next": after,
    }
    return {"v": 1, "epoch": 1, "id": "read", "status": "ok", "error": None, "retry": "none", "data": data}


class TestContentSummary(unittest.TestCase):
    def test_legacy_pages_count_each_part_once(self):
        for replies, expected in (
            ([page("stored")], summary("complete", 1, 0)),
            ([page("empty")], summary("complete", 1, 0)),
            ([page("stored", expected=None)], summary("partial", 1, 0)),
            ([page("gap")], summary("unreadable", 0, 1)),
            ([page("gap", partial_gap=True)], summary("partial", 0, 1, 1)),
            (
                [
                    page("stored", 0, 2, {**CURSOR, "ordinal": 0, "index": 1}),
                    page("stored", 0, 2, CURSOR),
                    page("gap", 1, 2),
                ],
                summary("partial", 1, 1),
            ),
        ):
            with self.subTest(expected=expected):
                transport = Mock()
                transport.read.side_effect = replies
                client = HostClient(transport, policy=AllowAllPolicyHook())
                consumer = CollectingResultConsumer()
                report = client.read_all(RECEIPT, consumer)
                self.assertEqual(report["content_summary"], expected)
                self.assertEqual(consumer.summary, report)

    def test_no_local_fullness_claim_after_resume(self):
        transport = Mock()
        transport.read.return_value = page("stored", 1, 2)
        consumer = CollectingResultConsumer()
        consumer.save_cursor(RECEIPT, CURSOR)
        client = HostClient(transport, policy=AllowAllPolicyHook())
        self.assertNotIn("content_summary", client.read_all(RECEIPT, consumer))

    def test_negotiated_summary_covers_the_whole_snapshot_after_resume(self):
        transport = UnixSocketTransport(content_summary=True, error_details=True)
        client = HostClient(transport, policy=AllowAllPolicyHook())
        consumer = CollectingResultConsumer()
        consumer.save_cursor(RECEIPT, CURSOR)
        hello = {
            "protocol": "host-read/1",
            "schema": hashlib.sha256((SCHEMAS / "host-read.json").read_bytes()).hexdigest(),
            "max_items": 128,
            "max_result": 25 << 20,
            "chunk": 65536,
            "error_details": hashlib.sha256((SCHEMAS / "error-details.json").read_bytes()).hexdigest(),
            "content_summary": hashlib.sha256((SCHEMAS / "content-summary.json").read_bytes()).hexdigest(),
        }
        reply = page("stored", 1, 2)
        reply["data"]["content_summary"] = summary("partial", 1, 1)
        local, peer = socket.socketpair()
        with local, peer, patch.object(transport, "_connect", return_value=local):
            _send_frame(peer, 4, encode({"id": "hello", "status": "ok", "data": hello}))
            _send_frame(peer, 4, encode(reply))
            report = client.read_all(RECEIPT, consumer)
            self.assertEqual(json.loads(_recv_frame(peer)[1])["payload"], hello)
        self.assertEqual(report["content_summary"], summary("partial", 1, 1))
        self.assertEqual(report["gaps"], 0)

    def test_reject_inconsistent_or_unnegotiated_summary(self):
        reply = page("gap")
        for bad in (
            None,
            summary("complete", 1, 0),
            summary("complete", 0, 1),
            summary("partial", 1, 1),
            summary("unreadable", 0, 1, 2),
            summary("unreadable", 0, 1.0),
            {**summary("unreadable", 0, 1), "unknown": 1},
        ):
            with self.subTest(bad=bad), self.assertRaises(SchemaError):
                if bad is not None:
                    reply["data"]["content_summary"] = bad
                validate_profile_reply(reply, reading=True, detailed=False, content_summary=True)
        reply["data"]["content_summary"] = summary("unreadable", 0, 1)
        with self.assertRaises(SchemaError):
            validate_profile_reply(reply, reading=True, detailed=False)
        validate_profile_reply(reply, reading=True, detailed=False, content_summary=True)
