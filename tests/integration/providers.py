"""Synthetic E08/E13. No live key discovery, external model or provider URL."""

import secrets
import sqlite3
import ssl
import subprocess
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from adapters.providers.attempt import Ledger, execute
from adapters.providers.protocol import CHANNELS, Hub, Packet, sha, strict
from adapters.providers.transports.transport import Loopback
from ops.scratch import Scratch

from .layers import false_layer, grid_result, inspect_pdf, tail_packet
from .provider_fixtures import Authority, cli, marker, profile
from .provider_peer import Peer

ROOT = Path(__file__).resolve().parents[2]

__all__ = ["Authority", "Peer", "Probe", "cli", "marker", "profile"]


class Probe(unittest.TestCase):
    def setUp(self):
        scratch = Scratch()
        self.dir = Path(scratch.__enter__())
        self.addCleanup(scratch.__exit__, None, None, None)
        self.ledger = Ledger(self.dir / "attempts")
        self.journal = sqlite3.connect(self.dir / "physical", isolation_level=None)
        self.journal.execute(
            "CREATE TABLE effects(id,op,slot,proof UNIQUE,nonce UNIQUE,PRIMARY KEY(id,op,slot))"
        )
        self.addCleanup(self.ledger.db.close)
        self.addCleanup(self.journal.close)
        self.pin = secrets.token_bytes(32)

    def invoke(self, name, fault=None, n=39):
        p = profile(name)
        packet = Packet(("A", "B"), ("C",), "inspect", marker(n))
        uploads = (packet.png,) if name.startswith("hub-") else ()
        if fault in ("two", "upload_lost", "upload.armed"):
            p = replace(
                p, layers=p.layers | {"whole", "hidden", "attachments", "inventory"}
            )
            uploads = (b"%PDF-1.4 synthetic 1", b"%PDF-1.4 synthetic 2")
        a = Authority(self.pin)
        a.bind(p, packet, uploads)
        a.fail = fault
        peer = Peer(p, packet, self.dir, a, fault)
        key = sha([name, fault, n])
        args = (p, packet, key, self.ledger, self.journal, a, self.pin, peer, uploads)
        result = execute(*args)
        if fault in ("lost", "timeout", "cancel", "revoked", "upload_lost", "lost_arm"):
            with self.assertRaises(ValueError):
                execute(*args)
            restored = Ledger(self.dir / ("restore" + key))
            with self.assertRaises(ValueError):
                execute(*args[:3], restored, *args[4:])
            restored.db.close()
        if fault in (
            "arm",
            "expired",
            "upload.armed",
            "call.armed",
            "lost_arm",
            "upload_lost",
        ):
            self.assertEqual(peer.calls, 0)
        else:
            self.assertEqual(peer.calls, 1)
        if fault in (None, "model", "usage"):
            reported, verified, usage = self.ledger.db.execute(
                "SELECT reported,verified,usage FROM observations WHERE id=?", (key,)
            ).fetchone()
            self.assertEqual(reported, "substitute" if fault == "model" else p.model)
            self.assertEqual(verified, None if fault == "model" else p.model)
            self.assertEqual(usage, None if fault == "usage" else 1)
        if fault == "two":
            self.assertFalse(peer.files)
            self.assertEqual(
                self.ledger.db.execute(
                    "SELECT sum(deleted) FROM cleanup WHERE id=?", (key,)
                ).fetchone()[0],
                2,
            )
        if fault == "upload_lost":
            self.assertEqual(
                self.ledger.db.execute(
                    "SELECT name FROM cleanup WHERE id=? AND deleted=0", (key,)
                ).fetchone()[0],
                next(iter(peer.files)),
            )
        if fault == "lost":
            bundle = a.scope["bundle"]
            bill = dict(id=key, bundle=bundle, confirmed=True, unit=p.unit, amount=1)
            with self.assertRaises(ValueError):
                self.ledger.settle(key, bundle, dict(bill, confirmed=False))
            self.ledger.settle(key, bundle, bill)
            self.ledger.settle(key, bundle, bill)
            with self.assertRaises(ValueError):
                self.ledger.settle(key, bundle, dict(bill, amount=0))
        return result

    def test_channels(self):
        for name in CHANNELS:
            for n in [39, 204]:
                self.assertEqual(self.invoke(name, n=n), {"A": str(n), "B": str(n)})
            for fault, expected in [
                ("lost", "unknown"),
                ("timeout", "timeout"),
                ("cancel", "cancelled"),
            ]:
                self.assertEqual(self.invoke(name, fault), expected)
            for fault in (
                "usage",
                "truncated",
                "model",
                "unreported",
                "revision",
                "account",
                "image_sha",
                "request_sha",
                "revoked",
                "physical",
                "expired",
                "arm",
                "lost_arm",
                "call.armed",
            ):
                self.assertEqual(self.invoke(name, fault), "invalid")
            print(
                name, "2 witnessed, 17 failures closed, one late settlement, external=0"
            )
        for route, fault in [
            ("codex", "early_error"),
            ("codex", "fresh_regular_file"),
            ("agy", "tool"),
            ("agy", "range_ok"),
            ("responses", "status"),
            ("hub-agy", "recovered"),
        ]:
            self.assertEqual(self.invoke(route, fault), "invalid")
        self.assertEqual(self.invoke("responses", "upload.armed"), "invalid")
        self.assertEqual(self.invoke("responses", "upload_lost"), "unknown")
        self.assertEqual(self.invoke("responses", "two"), {"A": "39", "B": "39"})

    def test_separate_authorizations(self):
        p = profile("responses")
        packet = Packet(("A",), (), "inspect", marker(1))
        peer = Peer(p, packet, self.dir, None)
        for missing in ("data", "spend"):
            authority = Authority(self.pin)
            authority.bind(p, packet, ())
            setattr(authority, missing, False)
            with self.assertRaisesRegex(ValueError, "approval"):
                execute(
                    p,
                    packet,
                    missing,
                    self.ledger,
                    self.journal,
                    authority,
                    self.pin,
                    peer,
                )
        self.assertEqual(peer.calls, 0)
        self.assertEqual(
            self.ledger.db.execute("SELECT count(*) FROM attempts").fetchone()[0], 0
        )

    def test_layer_controls(self):
        pdf = false_layer()
        hidden, pixel = inspect_pdf(pdf)
        self.assertEqual((hidden, pixel), ("999", 204))
        original = Packet(("A", "B"), ("C",), "")
        p = profile("responses")
        p = replace(
            p, layers=p.layers | {"whole", "hidden", "attachments", "inventory"}
        )
        for key, packet, expected in [
            ("native", replace(original, pdf=pdf), "204"),
            ("hidden", replace(original, text=hidden), "999"),
            ("crop", replace(original, png=marker(pixel)), "204"),
            ("both", replace(original, text=hidden, png=marker(pixel)), "204"),
            ("neither", original, None),
        ]:
            authority = Authority(self.pin)
            authority.bind(p, packet, ())
            peer = Peer(p, packet, self.dir, authority)
            self.assertEqual(
                execute(
                    p, packet, key, self.ledger, self.journal, authority, self.pin, peer
                ),
                {"A": expected, "B": expected},
            )
        packet, expected = tail_packet()
        self.assertEqual(expected, {"A1001": "27", "B1001": None})
        self.assertEqual(grid_result(packet), expected)
        for family in ("codex", "agy"):
            self.assertEqual(profile(family).model, profile("hub-" + family).model)

    def test_bounds(self):
        packet = Packet(("A",), ("B",), "inspect", marker(51))
        for name in CHANNELS:
            p = profile(name)
            for option in [
                dict(layers={"text"}),
                dict(synthetic=False),
                dict(isolation=False),
                dict(expires=0),
                dict(max_bytes=8),
            ]:
                with self.assertRaises(ValueError):
                    replace(p, **option).prepare(packet, ())
        with self.assertRaisesRegex(ValueError, "image binding"):
            profile("hub-agy").prepare(packet, (marker(52),))
        with self.assertRaisesRegex(ValueError, "modality"):
            profile("responses").prepare(replace(packet, pdf=b"%PDF-1.4 hidden"), ())
        for check in Hub.checks:
            with self.assertRaises(ValueError):
                replace(profile("hub-agy"), checked=Hub.checks - {check}).prepare(
                    packet, (packet.png,)
                )
        with self.assertRaises(ValueError):
            CHANNELS["hub-agy"].prepare("trial", packet, ["same", "same"])
        with self.assertRaises(ValueError):
            strict('{"A":"0","A":"1"}')
        for bad in [{"B": "1"}, {}, {"A": 0}]:
            with self.assertRaises(ValueError):
                packet.validate(bad)
        self.assertEqual(
            self.journal.execute("SELECT count(*) FROM effects").fetchone()[0], 0
        )

    def test_transport(self):
        cert = self.dir / "ca.pem"
        key = self.dir / "tls.key"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                key,
                "-out",
                cert,
            ],
            check=True,
            capture_output=True,
        )
        seen = []

        class Server(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                seen.append(
                    (
                        self.path,
                        self.headers.get("Authorization"),
                        strict(self.rfile.read(int(self.headers["Content-Length"]))),
                    )
                )
                self.send_response([200, 429, 503, 307][len(seen) - 1])
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        server = HTTPServer(("127.0.0.1", 0), Server)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = Loopback(server.server_port, cert, "mock-key")
        adapter = CHANNELS["responses"]
        packet = Packet(("A",), (), "inspect", pdf=b"%PDF-1.4 synthetic hidden 8000")
        body = adapter.prepare("trial", packet)
        self.assertEqual(client.send(adapter.path, body, "1"), {})
        for code in (429, 503, 307):
            with self.assertRaisesRegex(ValueError, str(code)):
                client.send(adapter.path, body, str(code))
        self.assertEqual(seen, [(adapter.path, "Bearer mock-key", body)] * 4)
        self.assertFalse(body["store"])
        self.assertIn("file_data", body["input"][0]["content"][1])


if __name__ == "__main__":
    unittest.main()
