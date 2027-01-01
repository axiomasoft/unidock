"""Contract checks for the optional host error-details profile."""

import hashlib
import json
import socket
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters.host.sdk import (
    AllowAllPolicyHook,
    CollectingResultConsumer,
    HostClient,
    HostClientError,
    SchemaError,
    UnixSocketTransport,
)
from adapters.host.sdk.schemas import validate_profile_reply
from adapters.host.sdk.unix_transport import _recv_frame, _send_frame
from adapters.wire import encode

ROOT = Path(__file__).resolve().parents[2]


class HostErrorDetails(unittest.TestCase):
    def test_capacity_limit_is_distinct_without_changing_the_wire_code(self):
        transport = UnixSocketTransport(error_details=True)
        client = HostClient(transport)
        payload = {
            "class": "installation_limit",
            "stage": "storage",
            "owner": "operator",
            "retryable": False,
            "reason": "capacity_exhausted",
        }
        reply = {
            "v": 1,
            "epoch": 1,
            "id": "send",
            "status": "error",
            "error": "Limit",
            "retry": "none",
            "data": None,
            "error_details": payload,
        }
        local, peer = socket.socketpair()
        with local, peer, patch.object(transport, "_connect", return_value=local):
            sha = hashlib.sha256((ROOT / "schemas/host/v1/error-details.json").read_bytes()).hexdigest()
            ingest_sha = hashlib.sha256((ROOT / "schemas/host/v1/host-ingest.json").read_bytes()).hexdigest()
            hello = {
                "protocol": "host-ingest/1",
                "max_bytes": 12 << 20,
                "chunk": 65536,
                "schema": ingest_sha,
                "error_details": sha,
            }
            _send_frame(peer, 4, encode({"id": "hello", "status": "ok", "data": hello}))
            _send_frame(peer, 4, encode(reply))
            wire = transport.ingest({}, b"")
            self.assertEqual(json.loads(_recv_frame(peer)[1])["payload"], hello)
        with self.assertRaises(HostClientError) as failure:
            client._validate_ingest_reply(wire)
        self.assertEqual(failure.exception.code, "Limit")
        self.assertEqual(failure.exception.retry, "none")
        self.assertEqual(failure.exception.details.reason, "capacity_exhausted")
        self.assertFalse(failure.exception.details.retryable)
        self.assertEqual(failure.exception.details.owner, "operator")
        for invalid in [
            {**reply, "error_details": None},
            {**reply, "error_details": {**payload, "retryable": True}},
            {**reply, "error_details": {**payload, "extra": "arbitrary"}},
            {**reply, "error": "Denied"},
            {**reply, "retry": "lookup"},
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(SchemaError):
                validate_profile_reply(invalid, reading=False, detailed=True)
        with self.assertRaises(SchemaError):
            validate_profile_reply(reply, reading=False, detailed=False)
        del reply["error_details"]
        validate_profile_reply(reply, reading=False, detailed=False)

    def test_refused_negotiation_precedes_manifest_and_body(self):
        transport = UnixSocketTransport(error_details=True)
        local, peer = socket.socketpair()
        with local, peer, patch.object(transport, "_connect", return_value=local):
            _send_frame(peer, 4, encode({"id": "hello", "status": "ok", "data": {}}))
            with self.assertRaisesRegex(SchemaError, "hello_handshake_mismatch"):
                transport.ingest({"delivery_key": "test"}, b"not-sent")
            self.assertEqual(json.loads(_recv_frame(peer)[1])["op"], "hello")
            self.assertEqual(peer.recv(1), b"")

    def test_failed_snapshot_details_reach_read_all(self):
        transport = UnixSocketTransport(error_details=True)
        client = HostClient(transport, policy=AllowAllPolicyHook())
        receipt = {"state": "accepted", "doc": "d", "rev": "r", "request_sha": "a" * 64, "replica_alive": True}
        reply = {
            "v": 1,
            "epoch": 1,
            "id": "read",
            "status": "ok",
            "error": None,
            "retry": "none",
            "data": {"state": "failed", "reason": "reader_failed"},
            "error_details": {
                "class": "internal",
                "stage": "reader",
                "owner": "developer",
                "retryable": False,
                "reason": "reader_failed",
            },
        }
        local, peer = socket.socketpair()
        with local, peer, patch.object(transport, "_connect", return_value=local):
            hello = {
                "protocol": "host-read/1",
                "schema": hashlib.sha256((ROOT / "schemas/host/v1/host-read.json").read_bytes()).hexdigest(),
                "max_items": 128,
                "max_result": 25 << 20,
                "chunk": 65536,
                "error_details": hashlib.sha256((ROOT / "schemas/host/v1/error-details.json").read_bytes()).hexdigest(),
            }
            _send_frame(peer, 4, encode({"id": "hello", "status": "ok", "data": hello}))
            _send_frame(peer, 4, encode(reply))
            with self.assertRaises(HostClientError) as failure:
                client.read_all(receipt, CollectingResultConsumer())
        self.assertEqual(failure.exception.code, "reader_failed")
        self.assertEqual(failure.exception.details.owner, "developer")
        self.assertFalse(failure.exception.details.retryable)
