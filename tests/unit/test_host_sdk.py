"""Unit tests for deploy profiles and extensible D18 Host SDK."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from adapters.host import (
    AllowAllPolicyHook,
    AllowlistPolicyHook,
    CollectingResultConsumer,
    HostClient,
    IngestManifestBuilder,
    PolicyDeniedError,
    PolicyHook,
    ReceiptConflictError,
    ResultConsumer,
    SchemaError,
    validate_manifest,
)

ROOT = Path(__file__).resolve().parents[2]


class _StubTransport:
    def __init__(self) -> None:
        self.ingested: list[tuple[dict, bytes]] = []
        self.pages: list[dict] = []
        self.feedbacks: list[dict] = []

    def ingest(self, manifest: dict, data: bytes) -> dict:
        self.ingested.append((manifest, data))
        return {
            "v": 1,
            "id": "send",
            "status": "ok",
            "retry": "none",
            "epoch": 1,
            "error": None,
            "data": {
                "state": "accepted",
                "doc": "doc-1",
                "rev": "rev-1",
                "request_sha": hashlib.sha256(b"req").hexdigest(),
                "replica_alive": True,
            },
        }

    def status(self, manifest: dict) -> dict:
        return {
            "v": 1,
            "id": "status",
            "status": "ok",
            "retry": "none",
            "epoch": 1,
            "error": None,
            "data": {"state": "absent"},
        }

    def read(self, receipt: dict, query: dict) -> dict:
        after = (query.get("page") or {}).get("after")
        idx = 0 if after is None else after["ordinal"]
        return {
            "v": 1,
            "id": "read",
            "epoch": 1,
            "retry": "none",
            "status": "ok",
            "error": None,
            "data": self.pages[idx],
        }

    def feedback(self, receipt: dict, payload: dict) -> dict:
        self.feedbacks.append(payload)
        return {"status": "ok", "data": {"issue": "iss-1"}}


class HostSdkTests(unittest.TestCase):
    def test_deploy_profiles_exist_and_keep_safe_defaults(self):
        profiles = {
            "cpu-only": "FS_CASCADE_SCHEME=cpu-only",
            "cpu-hybrid-agent": "FS_CASCADE_SCHEME=cpu-hybrid-agent",
            "gpu-hybrid": "FS_CASCADE_SCHEME=gpu-hybrid",
        }
        for name, expected_scheme in profiles.items():
            env_path = ROOT / f"deploy/profiles/{name}.env"
            yaml_path = ROOT / f"deploy/profiles/{name}.yaml"
            self.assertTrue(env_path.is_file(), env_path)
            self.assertTrue(yaml_path.is_file(), yaml_path)
            env_text = env_path.read_text(encoding="utf-8")
            yaml_text = yaml_path.read_text(encoding="utf-8")
            self.assertIn(expected_scheme, env_text)
            self.assertIn("FS_AGENT_GRANT=false", env_text)
            self.assertIn("FS_GPU_ENABLED=false", env_text)
            self.assertIn("network_mode: none", yaml_text)
            runtime_line = next(ln for ln in env_text.splitlines() if ln.startswith("FS_RUNTIME="))
            runtime = json.loads(runtime_line.split("=", 1)[1])
            self.assertEqual(runtime["block_codec"], "zstd1")
        self.assertIn("FS_CASCADE_SCHEME", (ROOT / "deploy/host.env.example").read_text(encoding="utf-8"))

    def test_manifest_builder_override_and_validation(self):
        class CustomBuilder(IngestManifestBuilder):
            def make_delivery_key(self, *, object_key, version_key, occurrence, sha, version_no):
                return f"custom_{object_key}_v{version_no}"

            def make_acl(self, *, object_key, occurrence, origin, acl):
                return "team_a"

        builder = CustomBuilder()
        manifest, data = builder.build_direct(b"hello world", object_key="doc1")
        validate_manifest(manifest)
        self.assertEqual(manifest["delivery_key"], "custom_doc1_v1")
        self.assertEqual(manifest["acl"], "team_a")
        self.assertEqual(manifest["external"]["occurrence"], "direct")
        self.assertEqual(manifest["origin"], [])
        self.assertEqual(data, b"hello world")

        origin = [{"kind": "bundle", "id": "zip1", "version": "v1", "ordinal": 0, "inventory": "inv1"}]
        arch_manifest, _ = builder.build_archive_entry(
            b"entry",
            object_key="doc2",
            version_key="vk1",
            occurrence="slot0",
            origin=origin,
        )
        validate_manifest(arch_manifest)
        self.assertEqual(arch_manifest["origin"], origin)
        with self.assertRaises(SchemaError):
            builder.build_archive_entry(b"bad", object_key="doc3", version_key="1", occurrence="direct", origin=origin)
        with self.assertRaises(SchemaError):
            builder.build_archive_entry(b"bad", object_key="doc3", version_key="1", occurrence="slot0", origin=[])

    def test_policy_hook_defaults_fail_closed(self):
        transport = _StubTransport()
        client = HostClient(transport)  # default PolicyHook denies everything
        manifest, data = client.builder.build_direct(b"abc", object_key="obj1")
        with self.assertRaises(PolicyDeniedError):
            client.ingest(manifest, data)
        self.assertEqual(transport.ingested, [])

        class NarrowHook(AllowAllPolicyHook):
            def before_consume(self, receipt, part, item):
                if item["value"].get("secret"):
                    raise PolicyDeniedError("secret_blocked", code="Denied")

        narrow_client = HostClient(transport, policy=NarrowHook())
        with self.assertRaises(PolicyDeniedError):
            narrow_client.policy.before_consume({}, {}, {"value": {"secret": True}})

    def test_allowlist_policy_and_conflict_check(self):
        origin = [{"kind": "bundle", "id": "root", "version": "a", "ordinal": 0, "inventory": "inv"}]
        policy = AllowlistPolicyHook(allowed_acls=("acl",), allow_direct=True, allowed_paths={"slot": origin})
        transport = _StubTransport()
        client = HostClient(transport, policy=policy)
        m, data = client.builder.build_direct(b"ok", object_key="k1")
        receipt = client.ingest(m, data)
        self.assertEqual(receipt["state"], "accepted")

        with self.assertRaises(ReceiptConflictError):
            client.ingest(m, b"tampered")

        bad_arch, bad_data = client.builder.build_archive_entry(
            b"x", object_key="k2", version_key="1", occurrence="other", origin=origin
        )
        with self.assertRaises(PolicyDeniedError):
            client.ingest(bad_arch, bad_data)

    def test_result_consumer_gap_preservation_and_cursor_resume(self):
        reader_sha = "a" * 64
        checksum = "b" * 64
        transport = _StubTransport()
        addr1 = {
            "v": 1,
            "space": "sp1",
            "rev": "rev-1",
            "snap": "sn1",
            "part": "sheet1",
            "ref": "row1",
            "selector": {"kind": "record", "path": ["1"]},
        }
        addr2 = {
            "v": 1,
            "space": "sp1",
            "rev": "rev-1",
            "snap": "sn1",
            "part": "sheet1",
            "ref": "row1",
            "selector": {"kind": "record", "path": ["1"]},
        }
        transport.pages = [
            {
                "state": "page",
                "space": "sp1",
                "snap": "sn1",
                "rev": "rev-1",
                "reader": reader_sha,
                "inventory": "complete",
                "reason": None,
                "expected": 2,
                "part": {
                    "id": "sheet1",
                    "ordinal": 0,
                    "state": "stored",
                    "blocks": 1,
                    "reason": None,
                    "name": "Sheet1",
                    "visibility": "visible",
                    "format": "xlsx",
                    "date1904": False,
                },
                "items": [{"address": addr1, "value": {"row": 1}}, {"address": addr2, "value": {"row": 1}}],
                "next": {"snap": "sn1", "ordinal": 1, "block": 0, "index": 0, "checksum": checksum},
            },
            {
                "state": "page",
                "space": "sp1",
                "snap": "sn1",
                "rev": "rev-1",
                "reader": reader_sha,
                "inventory": "complete",
                "reason": None,
                "expected": 2,
                "part": {
                    "id": "sheet2",
                    "ordinal": 1,
                    "state": "gap",
                    "blocks": 0,
                    "reason": "biff_formula_projection",
                    "name": "Sheet2",
                    "visibility": "visible",
                    "format": "xls",
                    "date1904": False,
                },
                "items": [],
                "next": None,
            },
        ]
        client = HostClient(transport, policy=AllowAllPolicyHook())
        manifest, data = client.builder.build_direct(b"book", object_key="book1")
        receipt = client.ingest(manifest, data)
        consumer = CollectingResultConsumer()
        summary = client.read_all(receipt, consumer, poll_interval_s=0.0)
        self.assertEqual(summary["pages"], 2)
        self.assertEqual(summary["gaps"], 1)
        self.assertEqual(len(consumer.items), 1)  # deduplicated by address
        self.assertEqual(consumer.gaps[0]["reason"], "biff_formula_projection")
        self.assertIsNone(consumer.load_cursor(receipt))

        # Verify custom ResultConsumer can resume from saved cursor at ordinal 1.
        class ResumeConsumer(ResultConsumer):
            def __init__(self):
                self.gaps = []
                self.completed = None

            def load_cursor(self, r):
                return {"snap": "sn1", "ordinal": 1, "block": 0, "index": 0, "checksum": checksum}

            def on_gap(self, r, part, reason):
                self.gaps.append(reason)

            def on_complete(self, r, summary):
                self.completed = summary

        resumer = ResumeConsumer()
        summary2 = client.read_all(receipt, resumer, poll_interval_s=0.0)
        self.assertEqual(summary2["pages"], 1)
        self.assertEqual(resumer.gaps, ["biff_formula_projection"])

    def test_default_policy_hook_denies_all_four_hooks(self):
        hook = PolicyHook()
        for fn in (
            lambda: hook.before_ingest({}),
            lambda: hook.before_read({}, {}),
            lambda: hook.before_consume({}, {}, {}),
            lambda: hook.before_feedback({}, {}),
        ):
            with self.assertRaises(PolicyDeniedError):
                fn()

    def test_read_all_rejects_snapshot_change_and_address_mismatch(self):
        receipt = {"state": "accepted", "doc": "doc-1", "rev": "rev-1", "request_sha": "a" * 64, "replica_alive": True}
        reader_sha = "a" * 64
        checksum = "b" * 64
        addr = {
            "v": 1,
            "space": "sp1",
            "rev": "rev-1",
            "snap": "sn1",
            "part": "sheet1",
            "ref": "sheet1-row1",
            "selector": {"cell": "A1"},
        }
        other_addr = {**addr, "ref": "sheet1-row2"}
        stub = _StubTransport()
        stub.pages = [
            {
                "state": "page",
                "space": "sp1",
                "rev": "rev-1",
                "snap": "sn1",
                "reader": reader_sha,
                "inventory": "complete",
                "expected": 2,
                "reason": None,
                "part": {
                    "id": "sheet1",
                    "ordinal": 0,
                    "state": "stored",
                    "blocks": 1,
                    "reason": None,
                    "name": "Sheet1",
                    "visibility": "visible",
                    "format": "xlsx",
                    "date1904": False,
                },
                "items": [{"address": addr, "value": {"row": 1}}],
                "next": {"snap": "sn1", "ordinal": 1, "block": 0, "index": 0, "checksum": checksum},
            },
            {
                "state": "page",
                "space": "sp1",
                "rev": "rev-1",
                "snap": "sn2",
                "reader": reader_sha,
                "inventory": "complete",
                "expected": 2,
                "reason": None,
                "part": {
                    "id": "sheet2",
                    "ordinal": 1,
                    "state": "stored",
                    "blocks": 0,
                    "reason": None,
                    "name": "Sheet2",
                    "visibility": "visible",
                    "format": "xlsx",
                    "date1904": False,
                },
                "items": [],
                "next": None,
            },
        ]
        client = HostClient(stub, policy=AllowAllPolicyHook())
        with self.assertRaisesRegex(ReceiptConflictError, "snapshot_changed_mid_read"):
            client.read_all(receipt, CollectingResultConsumer(), poll_interval_s=0.0)

        class _MismatchTransport(_StubTransport):
            def read(self, receipt, query):
                return {
                    "v": 1,
                    "id": "read",
                    "epoch": 1,
                    "retry": "none",
                    "status": "ok",
                    "error": None,
                    "data": {
                        "state": "item",
                        "space": "sp1",
                        "snap": "sn1",
                        "rev": "rev-1",
                        "reader": reader_sha,
                        "inventory": "complete",
                        "reason": None,
                        "expected": 1,
                        "item": {"address": other_addr, "value": {"row": 2}},
                    },
                }

        client2 = HostClient(_MismatchTransport(), policy=AllowAllPolicyHook())
        with self.assertRaisesRegex(ReceiptConflictError, "address_mismatch"):
            client2.read_address(receipt, addr)

    def test_embed_overlay_exists_with_safe_defaults(self):
        embed_path = ROOT / "deploy/embed.yaml"
        self.assertTrue(embed_path.is_file())
        text = embed_path.read_text(encoding="utf-8")
        self.assertIn("FS_POLICY_MODE", text)
        self.assertIn("FS_ALLOWED_ACLS", text)
        self.assertIn("FS_DISABLED_TOOLS", text)
        self.assertIn("profiles: [sender]", text)
        self.assertIn("network_mode: none", text)

    def test_unix_socket_transport_and_streamed_read(self):
        import socket
        import struct
        import threading

        from adapters.host.sdk.unix_transport import (
            UnixSocketTransport,
            _recv_frame,
            _request_sha,
            _send_frame,
        )
        from adapters.wire import encode
        from ops.scratch import Scratch

        reader_sha = "a" * 64
        addr = {
            "v": 1,
            "space": "sp1",
            "rev": "rev-1",
            "snap": "sn1",
            "part": "sheet1",
            "ref": "row1",
            "selector": {"kind": "record", "path": ["1"]},
        }
        streamed_data = {
            "state": "page",
            "space": "sp1",
            "snap": "sn1",
            "rev": "rev-1",
            "reader": reader_sha,
            "inventory": "complete",
            "reason": None,
            "expected": 1,
            "part": {
                "id": "sheet1",
                "ordinal": 0,
                "state": "stored",
                "blocks": 1,
                "reason": None,
                "name": "Sheet1",
                "visibility": "visible",
                "format": "xlsx",
                "date1904": False,
            },
            "items": [{"address": addr, "value": {"row": 1}}],
            "next": None,
        }
        stream_bytes = encode(streamed_data)

        with Scratch() as tmp:
            sock_path = Path(tmp) / "library.sock"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(4)

            def serve_once() -> None:
                for _ in range(2):
                    conn, _ = srv.accept()
                    with conn:
                        _, hello_raw = _recv_frame(conn)
                        hello = json.loads(hello_raw.decode("utf-8"))
                        proto = hello["payload"]["protocol"]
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
                        _, req_raw = _recv_frame(conn)
                        req = json.loads(req_raw.decode("utf-8"))
                        if proto == "host-ingest/1":
                            # Drain chunk(s) and end frame
                            while True:
                                k, _ = _recv_frame(conn)
                                if k == 3:
                                    break
                            _send_frame(
                                conn,
                                4,
                                encode(
                                    {
                                        "v": 1,
                                        "id": req["id"],
                                        "epoch": 1,
                                        "status": "ok",
                                        "retry": "none",
                                        "error": None,
                                        "data": {
                                            "state": "accepted",
                                            "doc": "doc-1",
                                            "rev": "rev-1",
                                            "request_sha": _request_sha("host", req["payload"]),
                                            "replica_alive": True,
                                        },
                                    }
                                ),
                            )
                        else:
                            _send_frame(conn, 2, stream_bytes)
                            _send_frame(
                                conn,
                                3,
                                struct.pack(">Q", len(stream_bytes)) + hashlib.sha256(stream_bytes).digest(),
                            )
                            _send_frame(
                                conn,
                                4,
                                encode(
                                    {
                                        "v": 1,
                                        "id": req["id"],
                                        "epoch": 1,
                                        "status": "ok",
                                        "retry": "none",
                                        "error": None,
                                        "data": {
                                            "state": "stream",
                                            "bytes": len(stream_bytes),
                                            "sha": hashlib.sha256(stream_bytes).hexdigest(),
                                        },
                                    }
                                ),
                            )

            th = threading.Thread(target=serve_once, daemon=True)
            th.start()
            try:
                transport = UnixSocketTransport(sock_path, source="host", timeout_s=5.0)
                client = HostClient(transport, policy=AllowAllPolicyHook())
                manifest, data = client.builder.build_direct(b"hello unix", object_key="u1")
                receipt = client.ingest(manifest, data)
                self.assertEqual(receipt["state"], "accepted")
                consumer = CollectingResultConsumer()
                summary = client.read_all(receipt, consumer, poll_interval_s=0.0)
                self.assertEqual(summary["items"], 1)
                self.assertEqual(consumer.parts[0]["name"], "Sheet1")
            finally:
                th.join(timeout=5.0)
                srv.close()

    def test_snapshot_to_domain_document_bridge(self):
        from adapters.extensions import snapshot_to_domain_document

        addr = {
            "v": 1,
            "space": "sp1",
            "rev": "rev-1",
            "snap": "sn1",
            "part": "sheet1",
            "ref": "row1",
            "selector": {"kind": "record", "path": ["1"]},
        }
        parts = [
            {
                "id": "sheet1",
                "ordinal": 0,
                "state": "stored",
                "name": "Sheet1",
                "visibility": "visible",
                "format": "xlsx",
            },
            {
                "id": "p2",
                "ordinal": 1,
                "state": "gap",
                "reason": "ocr_unavailable",
                "name": "Scan",
                "visibility": "visible",
                "format": "pdf",
            },
        ]
        items = [
            {
                "address": addr,
                "value": {
                    "row": 1,
                    "strings": {"A1": "Item"},
                    "cells": {
                        "A1": {
                            "cell": "A1",
                            "type": "s",
                            "cache": {"state": "present"},
                            "visibility": {"row": False, "col": False},
                        },
                        "B1": {
                            "cell": "B1",
                            "type": "n",
                            "cache": {"state": "present", "lexeme": "123.45"},
                            "visibility": {"row": False, "col": False},
                        },
                        "C1": {
                            "cell": "C1",
                            "type": "n",
                            "cache": {"state": "present", "lexeme": "999"},
                            "visibility": {"row": True, "col": False},
                        },
                    },
                },
            }
        ]
        doc = snapshot_to_domain_document("d1", parts, items, family_id="f1", cohort="validation")
        self.assertEqual(len(doc.blocks), 2)
        self.assertEqual(doc.blocks[0].role, "table")
        self.assertEqual(doc.blocks[0].metadata["sheet_name"], "Sheet1")
        cells = doc.blocks[0].table["cells"]
        self.assertEqual(len(cells), 3)
        by_cell = {c["cell"]: c for c in cells}
        self.assertEqual(by_cell["A1"]["visibility"], "visible")
        self.assertEqual(by_cell["B1"]["visibility"], "visible")
        self.assertEqual(by_cell["C1"]["visibility"], "hidden")
        self.assertTrue(by_cell["C1"]["visibility_detail"]["row"])
        self.assertEqual(by_cell["A1"]["physical_row"], 1)
        self.assertEqual(by_cell["A1"]["address"]["selector"], {"cell": "A1"})
        self.assertEqual(doc.blocks[1].role, "unreadable")
        self.assertEqual(doc.blocks[1].text, "ocr_unavailable")


if __name__ == "__main__":
    unittest.main()
