"""Unit tests for 12 MiB handshake, embed-standalone profile, Dockerfile.bridge, and BridgePolicyHook."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import threading
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters.host import AllowAllPolicyHook, AuthorityUnavailableError, HostClient, PolicyDeniedError, SchemaError
from adapters.host.sdk.bridge import BridgePolicyHook
from adapters.host.sdk.client import DEFAULT_POLL_ATTEMPTS, DEFAULT_POLL_INTERVAL_S
from adapters.host.sdk.unix_transport import (
    MAX_INGEST_BYTES,
    UnidockBinaryTransport,
    UnixSocketTransport,
    _recv_frame,
    _send_frame,
)
from adapters.wire import encode
from ops.scratch import Scratch

ROOT = Path(__file__).resolve().parents[2]


class HostBridgeAndHardeningTests(unittest.TestCase):
    def test_unix_transport_default_max_bytes_is_12_mib(self) -> None:
        self.assertEqual(MAX_INGEST_BYTES, 12 << 20)
        t = UnixSocketTransport("/nonexistent.sock")
        self.assertEqual(t.max_bytes, 12 << 20)

    def test_unix_transport_handles_early_limit_close_during_upload(self) -> None:
        seen_hello: dict = {}

        with Scratch() as tmp:
            sock_path = Path(tmp) / "limit.sock"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(2)

            def serve() -> None:
                conn, _ = srv.accept()
                with conn:
                    _, raw_hello = _recv_frame(conn)
                    hello = json.loads(raw_hello.decode("utf-8"))
                    seen_hello.update(hello["payload"])
                    _send_frame(
                        conn,
                        4,
                        encode(
                            {
                                "v": 1,
                                "id": "hello",
                                "epoch": 1,
                                "status": "ok",
                                "retry": "none",
                                "error": None,
                                "data": hello["payload"],
                            }
                        ),
                    )
                    _, raw_req = _recv_frame(conn)
                    req = json.loads(raw_req.decode("utf-8"))
                    _send_frame(
                        conn,
                        4,
                        encode(
                            {
                                "v": 1,
                                "id": req["id"],
                                "epoch": 1,
                                "status": "error",
                                "retry": "none",
                                "error": "Limit",
                                "data": None,
                            }
                        ),
                    )

            th = threading.Thread(target=serve, daemon=True)
            th.start()
            try:
                t = UnixSocketTransport(sock_path, source="host", timeout_s=5.0)
                c = HostClient(t, policy=AllowAllPolicyHook())
                oversized = b"x" * ((12 << 20) + 1)
                manifest, data = c.builder.build_direct(oversized, object_key="big1")
                reply = t.ingest(manifest, data)
                self.assertEqual(seen_hello["max_bytes"], 12 << 20)
                self.assertEqual(reply["status"], "error")
                self.assertEqual(reply["error"], "Limit")
            finally:
                th.join(timeout=5.0)
                srv.close()

    def test_embed_standalone_and_bridge_dockerfile_safe_defaults(self) -> None:
        standalone = (ROOT / "deploy/embed-standalone.yaml").read_text(encoding="utf-8")
        self.assertNotIn("\n  app:", standalone)
        self.assertNotIn("\n  db:", standalone)
        self.assertNotIn("\n  policy:", standalone)
        self.assertIn("\n  unidock-app:", standalone)
        self.assertIn("\n  unidock-bridge:", standalone)
        self.assertIn("unidock_ipc:/ipc:ro", standalone)
        self.assertIn("FS_TOOLS_CONFIG_HOST_PATH", standalone)
        self.assertIn("network_mode: none", standalone)

        embed = (ROOT / "deploy/embed.yaml").read_text(encoding="utf-8")
        self.assertIn("profiles: [bridge]", embed)
        self.assertIn("ipc:/ipc:ro", embed)

        dockerfile = (ROOT / "deploy/Dockerfile.bridge").read_text(encoding="utf-8")
        self.assertIn("jsonschema==4.26.0", dockerfile)
        self.assertIn("USER 11002:33", dockerfile)
        self.assertIn("adapters.host.sdk.bridge", dockerfile)

        # Validate both Compose configs cleanly when docker compose CLI is available.
        for args in (
            ["docker", "compose", "-f", str(ROOT / "deploy/embed-standalone.yaml"), "config", "-q"],
            [
                "docker",
                "compose",
                "-f",
                str(ROOT / "deploy/compose.yaml"),
                "-f",
                str(ROOT / "deploy/embed.yaml"),
                "config",
                "-q",
            ],
        ):
            res = subprocess.run(args, capture_output=True, text=True, timeout=30)  # noqa: S603
            self.assertEqual(res.returncode, 0, f"{args}: {res.stderr}")

    def test_bridge_policy_hook_enforces_acl_alphabet_and_modes(self) -> None:
        with self.assertRaises(ValueError):
            BridgePolicyHook(allowed_acls=["tenant:*"])
        with self.assertRaises(ValueError):
            BridgePolicyHook(allowed_acls=["*"])
        with self.assertRaises(ValueError):
            BridgePolicyHook(mode="allow_all")

        policy = BridgePolicyHook(mode="host_direct_and_allowlist", allowed_acls=["namespace_*"])
        c = HostClient(object(), policy=policy)  # type: ignore[arg-type]
        m_ok, _ = c.builder.build_direct(b"ok", object_key="d1", acl="namespace_42")
        policy.before_ingest(m_ok)

        m_denied, _ = c.builder.build_direct(b"ok", object_key="d2", acl="other_42")
        with self.assertRaises(PolicyDeniedError):
            policy.before_ingest(m_denied)

        with self.assertRaises(SchemaError):
            c.builder.build_direct(b"ok", object_key="d3", acl="tenant:42")

        strict = BridgePolicyHook(mode="strict_allowlist", allowed_acls=["namespace_*"])
        with self.assertRaises(PolicyDeniedError):
            strict.before_ingest(m_ok)

    def test_binary_transport_scratch_dir_and_stream_memfd(self) -> None:
        stub_src = """#!/usr/bin/env python3
import hashlib, json, sys
op, data_arg, manifest_arg = sys.argv[1], sys.argv[2], sys.argv[3]
assert manifest_arg.startswith("@"), manifest_arg
with open(manifest_arg[1:], "rb") as f:
    manifest = json.loads(f.read().decode("utf-8"))
with open(data_arg, "rb") as f:
    payload = f.read()
assert len(payload) == manifest["bytes"]
assert hashlib.sha256(payload).hexdigest() == manifest["sha"]
print(json.dumps({
    "v": 1, "id": "send", "epoch": 1, "status": "ok", "retry": "none", "error": None,
    "data": {"state": "accepted", "doc": "d1", "rev": "r1", "request_sha": "a" * 64, "replica_alive": True},
}))
"""
        with Scratch() as tmp:
            base = Path(tmp)
            stub = base / "fake-unidock"
            stub.write_text(stub_src, encoding="utf-8")
            stub.chmod(stat.S_IRWXU)
            alt_scratch = base / "alt-scratch"
            alt_scratch.mkdir(mode=0o700)

            client = HostClient(object(), policy=AllowAllPolicyHook())  # type: ignore[arg-type]
            manifest, data = client.builder.build_direct(b"memfd payload", object_key="m1")

            # Custom scratch_dir avoids ops.scratch.Scratch (<unidock_root>/tmp).
            with patch("ops.scratch.Scratch", side_effect=AssertionError("must not touch package tmp")):
                t_dir = UnidockBinaryTransport(stub, scratch_dir=alt_scratch, timeout_s=10.0)
                r_dir = t_dir.ingest(manifest, data)
                self.assertEqual(r_dir["data"]["state"], "accepted")
                self.assertEqual(list(alt_scratch.iterdir()), [])

                # Stream mode uses memfd_create + /proc/self/fd without any disk staging.
                if hasattr(os, "memfd_create"):
                    t_stream = UnidockBinaryTransport(stub, stream=True, timeout_s=10.0)
                    r_stream = t_stream.ingest(manifest, data)
                    self.assertEqual(r_stream["data"]["state"], "accepted")

    def test_host_client_pending_wait_defaults_and_timeout(self) -> None:
        self.assertEqual(DEFAULT_POLL_ATTEMPTS, 300)
        self.assertEqual(DEFAULT_POLL_INTERVAL_S, 0.1)

        class _PendingTransport:
            def __init__(self, pending_count: int) -> None:
                self.pending_count = pending_count
                self.calls = 0

            def ingest(self, manifest, data):
                raise AssertionError

            def status(self, manifest):
                raise AssertionError

            def feedback(self, receipt, payload):
                raise AssertionError

            def read(self, receipt, query):
                self.calls += 1
                if self.calls <= self.pending_count:
                    return {
                        "v": 1,
                        "id": "read",
                        "epoch": 1,
                        "retry": "none",
                        "status": "ok",
                        "error": None,
                        "data": {"state": "pending"},
                    }
                return {
                    "v": 1,
                    "id": "read",
                    "epoch": 1,
                    "retry": "none",
                    "status": "ok",
                    "error": None,
                    "data": {
                        "state": "page",
                        "space": "s1",
                        "snap": "sn1",
                        "rev": "r1",
                        "reader": "a" * 64,
                        "inventory": "complete",
                        "reason": None,
                        "expected": 1,
                        "part": {
                            "id": "p1",
                            "ordinal": 0,
                            "state": "empty",
                            "blocks": 0,
                            "reason": "verified_empty",
                            "name": "S1",
                            "visibility": "visible",
                            "format": "xlsx",
                            "date1904": False,
                        },
                        "items": [],
                        "next": None,
                    },
                }

        from adapters.host import CollectingResultConsumer

        receipt = {"state": "accepted", "doc": "d1", "rev": "r1", "request_sha": "a" * 64, "replica_alive": True}
        tr = _PendingTransport(pending_count=35)
        client = HostClient(tr, policy=AllowAllPolicyHook(), default_poll_interval_s=0.0)
        summary = client.read_all(receipt, CollectingResultConsumer())
        self.assertEqual(summary["pages"], 1)
        self.assertEqual(tr.calls, 36)

        tr_timeout = _PendingTransport(pending_count=10_000)
        client2 = HostClient(tr_timeout, policy=AllowAllPolicyHook())
        with self.assertRaisesRegex(AuthorityUnavailableError, "snapshot_pending_timeout"):
            client2.read_all(receipt, CollectingResultConsumer(), pending_timeout_s=0.02, poll_interval_s=0.01)

    def test_pyproject_includes_extensions_and_jsonschema_pin(self) -> None:
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn("jsonschema==4.26.0", data["project"]["dependencies"])
        include = data["tool"]["setuptools"]["packages"]["find"]["include"]
        self.assertIn("extensions*", include)
        self.assertIn("adapters*", include)


if __name__ == "__main__":
    unittest.main()
