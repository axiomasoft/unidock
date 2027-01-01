"""Unit tests for Review Studio XSS/CSRF/DNS-rebinding/glob/locking security and Host SDK hardening."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import socket
import stat
import struct
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from adapters.host.review import ControlStore, SnapshotArchiveReviewStore, create_review_server
from adapters.host.review.__main__ import _listening_banner
from adapters.host.review.store import sanitize_download_filename
from adapters.host.review.ui_html import render_review_ui_html
from adapters.host.sdk import AllowAllPolicyHook, HostClient, SchemaError, UnixSocketTransport
from adapters.host.sdk import bridge as host_bridge
from adapters.host.sdk import client as sdk_client
from adapters.host.sdk import schemas as sdk_schemas
from adapters.host.sdk import unix_transport as sdk_unix
from adapters.host.sdk.unix_transport import _recv_frame, _send_frame
from adapters.wire import encode
from ops.scratch import Scratch
from tools.eval.snapshots import save_snapshot, verify_sha256sums

ROOT = Path(__file__).resolve().parents[2]
TOOLS_TEMPLATE = ROOT / "deploy/tools.example.json"


def _sample_snap(doc_id: str, family_id: str = "fam_sec", cohort: str = "validation") -> dict:
    return {
        "schema": "reference-snapshot/1",
        "snapshot_id": doc_id,
        "source_sha": "a" * 64,
        "family_id": family_id,
        "cohort": cohort,
        "status": "silver",
        "provenance": {
            "generator": "local-ocr/1",
            "model": "tesseract-best",
            "reviewer": None,
            "human_verified": False,
            "discrepancies": [],
        },
        "pages": [
            {
                "page": 1,
                "width_mpt": 595000.0,
                "height_mpt": 842000.0,
                "rotation": 0,
                "blocks": [
                    {
                        "block_id": "p1:b1",
                        "role": "title",
                        "bbox": [0.0, 0.0, 100.0, 20.0],
                        "pdf_mpt": [0.0, 0.0, 100.0, 20.0],
                        "text": "Initial",
                        "visibility": "visible",
                        "criticality": "normal",
                        "address_ref": "p1:b1",
                    }
                ],
            }
        ],
    }


def _raw_http(
    port: int, method: str, path: str, headers: dict[str, str], body: bytes | None = None
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host="Host" in headers)
        for k, v in headers.items():
            conn.putheader(k, v)
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders()
        if body is not None:
            conn.send(body)
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    finally:
        conn.close()


class ReviewStudioSecurityTests(unittest.TestCase):
    def test_ui_html_has_zero_innerhtml_and_escapes_token(self) -> None:
        html_doc = render_review_ui_html(auth_token='tok"<script>', csp_nonce="nonce123")  # noqa: S106  # test token
        self.assertNotIn("innerHTML", html_doc)
        self.assertIn('content="tok&quot;&lt;script&gt;"', html_doc)
        self.assertIn('nonce="nonce123"', html_doc)
        self.assertEqual(sanitize_download_filename("ok_1.pdf"), "ok_1.pdf")
        cleaned = sanitize_download_filename('evil"\r\nX-Injected: 1.pdf')
        self.assertNotIn("\r", cleaned)
        self.assertNotIn("\n", cleaned)
        self.assertNotIn('"', cleaned)

    def test_security_headers_dns_rebinding_csrf_token_and_glob_blocking(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            snaps_dir, unpacked_dir = root / "snapshots", root / "unpacked"
            (unpacked_dir / "common").mkdir(parents=True)
            (unpacked_dir / "common/DOC-1.txt").write_bytes(b"hello")
            save_snapshot(snaps_dir, _sample_snap("DOC-1"), compressed=True, subdir="common", update_manifest=True)

            store = SnapshotArchiveReviewStore(snaps_dir, unpacked_dir)
            control = ControlStore(
                store,
                template_tools_config=TOOLS_TEMPLATE,
                runtime_tools_config=root / "runtime/tools-active.json",
                audit_report_path=root / "audit.json",
                matrix_report_path=root / "matrix.json",
                learning_workspace=root / "ws",
            )
            # Glob and traversal doc_ids fail closed.
            for bad_id in ("*", "DOC-*", "DOC-?", "[A-Z]", "../DOC-1", ".hidden", "a\r\nb", "a b"):
                with self.assertRaisesRegex(ValueError, "unsafe_doc_id"):
                    store.get_document(bad_id)

            token = "secret-token-xyz-999"  # noqa: S105  # fake test token
            srv = create_review_server(store, control=control, host="127.0.0.1", port=0, auth_token=token)
            assert isinstance(srv, ThreadingHTTPServer)
            port = srv.server_port
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                # GET / emits strict nonce CSP and all security headers + injects token.
                code, hdrs, body = _raw_http(port, "GET", "/", {"Host": f"127.0.0.1:{port}"})
                self.assertEqual(code, 200)
                self.assertEqual(hdrs.get("x-frame-options"), "DENY")
                self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
                self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
                self.assertIn("script-src 'nonce-", hdrs.get("content-security-policy", ""))
                self.assertIn(token.encode("utf-8"), body)

                # DNS rebinding blocked (403).
                code, _, _ = _raw_http(
                    port, "GET", "/v1/review/documents", {"Host": "evil.attacker.com", "X-Unidock-Token": token}
                )
                self.assertEqual(code, 403)

                # Cross-site Sec-Fetch-Site blocked (403).
                code, _, _ = _raw_http(
                    port,
                    "GET",
                    "/v1/review/documents",
                    {"Host": f"127.0.0.1:{port}", "Sec-Fetch-Site": "cross-site", "X-Unidock-Token": token},
                )
                self.assertEqual(code, 403)

                # Cross-origin Origin blocked (403).
                code, _, _ = _raw_http(
                    port,
                    "POST",
                    "/v1/review/documents/DOC-1/status",
                    {
                        "Host": f"127.0.0.1:{port}",
                        "Origin": "https://evil.example",
                        "Content-Type": "application/json",
                        "X-Unidock-Token": token,
                    },
                    body=b'{"status":"disputed","reviewer":"bob"}',
                )
                self.assertEqual(code, 403)

                # Missing or invalid X-Unidock-Token rejected (401).
                code, _, _ = _raw_http(port, "GET", "/v1/review/documents", {"Host": f"127.0.0.1:{port}"})
                self.assertEqual(code, 401)
                code, _, _ = _raw_http(
                    port, "GET", "/v1/review/documents", {"Host": f"127.0.0.1:{port}", "X-Unidock-Token": "wrong"}
                )
                self.assertEqual(code, 401)

                # Simple-request form/text CSRF POST without application/json rejected (415).
                code, _, _ = _raw_http(
                    port,
                    "POST",
                    "/v1/review/documents/DOC-1/status",
                    {"Host": f"127.0.0.1:{port}", "Content-Type": "text/plain", "X-Unidock-Token": token},
                    body=b'{"status":"disputed","reviewer":"bob"}',
                )
                self.assertEqual(code, 415)

                # Valid authenticated API calls succeed & do NOT leak raw host source_path.
                code, _, raw = _raw_http(
                    port,
                    "GET",
                    "/v1/control/providers",
                    {"Host": f"127.0.0.1:{port}", "X-Unidock-Token": token},
                )
                self.assertEqual(code, 200)
                prov = json.loads(raw.decode("utf-8"))
                self.assertFalse(prov["source_path"].startswith("/"), prov["source_path"])

                # Unexpected 500 never leaks exception details or host paths.
                with patch.object(
                    store, "list_documents", side_effect=RuntimeError("/secret/host/path/db.sqlite exploded")
                ):
                    code, _, raw500 = _raw_http(
                        port,
                        "GET",
                        "/v1/review/documents",
                        {"Host": f"127.0.0.1:{port}", "X-Unidock-Token": token},
                    )
                self.assertEqual(code, 500)
                self.assertEqual(json.loads(raw500.decode("utf-8")), {"error": "internal_server_error"})
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=5)

    def test_unix_socket_umask_symlink_and_concurrent_store_and_audit_log(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            snaps_dir, unpacked_dir = root / "snapshots", root / "unpacked"
            unpacked_dir.mkdir(parents=True)
            for idx in range(4):
                save_snapshot(
                    snaps_dir,
                    _sample_snap(f"DOC-{idx}", f"fam_{idx}"),
                    compressed=True,
                    subdir="common",
                    update_manifest=True,
                )
            store = SnapshotArchiveReviewStore(snaps_dir, unpacked_dir)
            control = ControlStore(
                store,
                template_tools_config=TOOLS_TEMPLATE,
                runtime_tools_config=root / "runtime/tools-active.json",
                audit_report_path=root / "audit.json",
                matrix_report_path=root / "matrix.json",
                learning_workspace=root / "ws",
            )

            # Symlinked unix socket path rejected fail-closed.
            sym_sock = root / "sym.sock"
            sym_sock.symlink_to(root / "target.sock")
            with self.assertRaisesRegex(ValueError, "unix_socket_symlink_forbidden"):
                create_review_server(store, control=control, unix_socket=sym_sock)

            # Real unix socket created with 0o600 and _listening_banner never hits AttributeError.
            real_sock = root / "review.sock"
            u_srv = create_review_server(store, control=control, unix_socket=real_sock)
            try:
                mode = stat.S_IMODE(real_sock.lstat().st_mode)
                self.assertEqual(mode, 0o600)
                banner = _listening_banner(u_srv, host="127.0.0.1", unix_socket=real_sock)
                self.assertIn("unix:", banner)
            finally:
                u_srv.server_close()

            # Concurrent store & control mutations stay atomic and valid.
            def _mutate_doc(i: int) -> None:
                store.apply_amendments(
                    f"DOC-{i}",
                    [{"page": 1, "block_id": "p1:b1", "field": "text", "value": f"Edited-{i}"}],
                    reviewer=f"rev-{i}",
                    revision=store.get_document(f"DOC-{i}")["revision"],
                )

            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(_mutate_doc, range(4)))
            self.assertEqual(verify_sha256sums(snaps_dir, recursive=True), 4)

            # Control mutations append structured audit records.
            control.update_profile("codex-tera", {"actor": "alice", "enabled": True})
            control.update_settings({"actor": "alice", "agent_grant": True})
            audit_lines = [
                json.loads(ln) for ln in control.audit_log_path.read_text(encoding="utf-8").splitlines() if ln.strip()
            ]
            self.assertEqual([r["action"] for r in audit_lines], ["update_profile", "update_settings"])
            self.assertEqual(audit_lines[0]["actor"], "alice")

            # get_training_status() runs in O(N) without calling get_document().
            with patch.object(store, "get_document", side_effect=AssertionError("must not double-decompress")):
                tr = control.get_training_status()
            self.assertEqual(tr["total_snapshots"], 4)

    def test_host_sdk_lazy_import_single_validation_and_bounded_bridge(self) -> None:
        # Importing adapters.host.projections.tables must NOT force jsonschema import.
        probe = (
            "import sys; import adapters.host.projections.tables; "
            "assert 'jsonschema' not in sys.modules, 'eager jsonschema import!'; print('LAZY_OK')"
        )
        res = subprocess.run(  # noqa: S603
            [sys.executable, "-B", "-c", probe], cwd=str(ROOT), capture_output=True, text=True, timeout=15
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("LAZY_OK", res.stdout)

        # Streamed host.read validates response ONCE across UnixSocketTransport + HostClient.
        page_data: dict[str, object] = {
            "state": "page",
            "space": "sp1",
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
        }
        stream_bytes = encode(page_data)
        with Scratch() as tmp:
            sock_path = Path(tmp) / "read.sock"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(2)

            def serve_once() -> None:
                conn, _ = srv.accept()
                with conn:
                    _, raw_hello = _recv_frame(conn)
                    hello = json.loads(raw_hello.decode("utf-8"))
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
                    _, _raw_req = _recv_frame(conn)
                    _send_frame(conn, 2, stream_bytes)
                    _send_frame(conn, 3, struct.pack(">Q", len(stream_bytes)) + hashlib.sha256(stream_bytes).digest())
                    meta = {
                        "state": "stream",
                        "bytes": len(stream_bytes),
                        "sha": hashlib.sha256(stream_bytes).hexdigest(),
                    }
                    _send_frame(
                        conn,
                        4,
                        encode(
                            {
                                "v": 1,
                                "id": "read",
                                "epoch": 1,
                                "status": "ok",
                                "retry": "none",
                                "error": None,
                                "data": meta,
                            }
                        ),
                    )

            th = threading.Thread(target=serve_once, daemon=True)
            th.start()
            try:
                val_calls = {"validate": 0, "iter_errors": 0}
                real_validator = sdk_schemas._READ_VALIDATOR

                class _SpyValidator:
                    def validate(self, instance):
                        val_calls["validate"] += 1
                        return real_validator.validate(instance)

                    def iter_errors(self, instance):
                        val_calls["iter_errors"] += 1
                        return real_validator.iter_errors(instance)

                spy = _SpyValidator()
                receipt = {
                    "state": "accepted",
                    "doc": "d1",
                    "rev": "r1",
                    "request_sha": "a" * 64,
                    "replica_alive": True,
                }
                client = HostClient(UnixSocketTransport(sock_path, timeout_s=5.0), policy=AllowAllPolicyHook())
                with (
                    patch.object(sdk_unix, "_READ_VALIDATOR", spy),
                    patch.object(sdk_client, "_READ_VALIDATOR", spy),
                ):
                    got = client.read_page(receipt)
                self.assertEqual(got["state"], "page")
                # 1 request validation + 1 reply validation total (0 redundant iter_errors / 0 double validate on reply).
                self.assertEqual(val_calls["validate"], 2)
                self.assertEqual(val_calls["iter_errors"], 0)
            finally:
                th.join(timeout=5)
                srv.close()

            # Bridge rejects oversized stdin and symlink files.
            big_stdin = io.StringIO('{"a":"' + ("x" * ((1 << 20) + 100)) + '"}')
            with patch.object(sys, "stdin", big_stdin), self.assertRaisesRegex(SchemaError, "stdin_payload_too_large"):
                host_bridge.read_json_input(None)

            real_f = Path(tmp) / "real.json"
            real_f.write_text("{}", encoding="utf-8")
            sym_f = Path(tmp) / "sym.json"
            sym_f.symlink_to(real_f)
            with self.assertRaisesRegex(SchemaError, "manifest_symlink_forbidden"):
                host_bridge.read_regular_file(sym_f, max_bytes=1024, label="manifest")


if __name__ == "__main__":
    unittest.main()
