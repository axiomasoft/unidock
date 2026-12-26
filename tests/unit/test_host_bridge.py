"""Unit tests for 12 MiB handshake, embed-standalone profile, Dockerfile.bridge, and BridgePolicyHook."""
from __future__ import annotations

import json
from pathlib import Path
import socket
import subprocess
import threading
import unittest

from adapters.host import AllowAllPolicyHook, HostClient, PolicyDeniedError, SchemaError
from adapters.host.sdk.bridge import BridgePolicyHook
from adapters.host.sdk.unix_transport import MAX_INGEST_BYTES, UnixSocketTransport, _recv_frame, _send_frame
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
            res = subprocess.run(args, capture_output=True, text=True, timeout=30)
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


if __name__ == "__main__":
    unittest.main()
