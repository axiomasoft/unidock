"""The active reader advertises capabilities without sending a document or changing hello."""

import hashlib
import json
import socket
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters.host.sdk import HostClient, HostClientError, SchemaError, UnixSocketTransport
from adapters.host.sdk.unix_transport import _recv_frame, _send_frame
from adapters.wire import encode

SCHEMAS = Path(__file__).resolve().parents[2] / "schemas/host/v1"


def digest(name):
    return hashlib.sha256((SCHEMAS / name).read_bytes()).hexdigest()


def success():
    return {
        "v": 1,
        "id": "capabilities",
        "status": "ok",
        "data": {
            "formats": ["txt", "xml"],
            "reader_sha": "a" * 64,
            "pdf": "disabled",
            "limits": {
                "read_bytes": 12 << 20,
                "expanded": 16 << 20,
                "entries": 256,
                "rss": 256 << 20,
                "cpu_ms": 30000,
                "wall_ms": 30000,
            },
        },
        "epoch": 5,
        "error": None,
        "retry": "none",
    }


class HostCapabilities(unittest.TestCase):
    def exchange(self, reply, *, detailed=False):
        transport = UnixSocketTransport(error_details=detailed)
        local, peer = socket.socketpair()
        with local, peer, patch.object(transport, "_connect", return_value=local):
            hello = {
                "protocol": "host-ingest/1",
                "max_bytes": 12 << 20,
                "chunk": 65536,
                "schema": digest("host-ingest.json"),
            }
            if detailed:
                hello["error_details"] = digest("error-details.json")
            _send_frame(peer, 4, encode({"id": "hello", "status": "ok", "epoch": 5, "data": hello}))
            _send_frame(peer, 4, encode(reply))
            data = HostClient(transport).capabilities()
            self.assertEqual(json.loads(_recv_frame(peer)[1])["payload"], hello)
            request = json.loads(_recv_frame(peer)[1])
            self.assertEqual(request["op"], "host.capabilities")
            self.assertEqual(request["payload"], {"schema": digest("host-capabilities.json")})
            self.assertEqual(request["id"], "capabilities")
            self.assertEqual(peer.recv(1), b"")
            return data

    def test_base_and_structure_only_profiles(self):
        reply = success()
        self.assertEqual(self.exchange(reply), reply["data"])
        reply["data"]["formats"].append("pdf")
        reply["data"]["pdf"] = "structure_only"
        self.assertEqual(self.exchange(reply, detailed=True), reply["data"])

    def test_invalid_claims_are_never_advertised(self):
        for change in (
            {"formats": ["txt", "txt"]},
            {"formats": ["pdf"]},
            {"pdf": "structure_only"},
            {"pdf": "ocr"},
            {"reader_sha": "bad"},
            {"limits": {}},
            {"limits": {**success()["data"]["limits"], "read_bytes": 1}},
            {"extra": True},
        ):
            with self.subTest(change=change), self.assertRaises(SchemaError):
                reply = success()
                reply["data"].update(change)
                self.exchange(reply)
        for change in ({"id": "other"}, {"epoch": 6}, {"data": {"state": "absent"}}):
            with self.subTest(change=change), self.assertRaises(SchemaError):
                self.exchange({**success(), **change})

    def test_denial_and_transport_without_support_fail_closed(self):
        denied = {**success(), "status": "error", "error": "Denied", "data": None}
        with self.assertRaises(HostClientError) as failure:
            self.exchange(denied)
        self.assertEqual(failure.exception.code, "Denied")
        denied["error_details"] = {
            "class": "policy_denied",
            "stage": "authorization",
            "owner": "policy_owner",
            "retryable": False,
            "reason": "Denied",
        }
        with self.assertRaises(HostClientError) as detailed:
            self.exchange(denied, detailed=True)
        self.assertEqual(detailed.exception.details.owner, "policy_owner")
        with self.assertRaises(HostClientError):
            HostClient(object()).capabilities()
