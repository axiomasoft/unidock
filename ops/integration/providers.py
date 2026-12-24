"""Synthetic E08/E13. No live key discovery, external model or provider URL."""

import base64
import hmac
import secrets
import sqlite3
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import zlib
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from adapters.providers.attempt import Ledger, Profile, execute
from adapters.providers.protocol import CHANNELS, Hub, Packet, encode, sha, strict
from adapters.providers.transport import Loopback

from .layers import false_layer, grid_result, inspect_pdf, inspect_wire, tail_packet

ROOT = Path(__file__).resolve().parents[2]


def marker(n):
    def chunk(name, data):
        return (
            struct.pack(">I", len(data))
            + name
            + data
            + struct.pack(">I", zlib.crc32(name + data))
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes([0, n, 0, 0])))
        + chunk(b"IEND", b"")
    )


def profile(name):
    return Profile(
        name,
        "trial-" + name.removeprefix("hub-"),
        "synthetic",
        "1",
        True,
        frozenset({"text", "pixels"}),
        frozenset(Hub.checks),
        int(time.time()) + 600,
        synthetic=True,
    )


class Authority:
    data = spend = live = True
    epoch = 1
    budget = 1000000
    fail = None

    def __init__(self, key):
        self.key = key

    def bind(self, p, packet, uploads):
        public = dict(
            route=p.route, model=p.model, account=p.account, revision=p.revision
        )
        self.scope = dict(
            space="trial",
            source="demo",
            actor="operator",
            purpose="transport",
            paths=[["rev", "inventory", "ancestor"]],
            watermark="w1",
            layers=sorted(p.layers),
            bundle=sha(
                [
                    public,
                    packet.instruction(),
                    sha(packet.png),
                    sha(packet.pdf),
                    list(map(sha, uploads)),
                ]
            ),
        )

    @contextmanager
    def section(self, request):
        token = dict(
            request=request, nonce=secrets.token_hex(16), expires=time.time() + 3
        )
        if self.fail == "expired":
            token["expires"] -= 6
        signature = hmac.digest(self.key, encode(token), "sha256")
        if self.fail == request["action"]:
            signature = b"invalid"
        if self.fail == "lost_arm" and request["action"] == "call.armed":
            self.live = False
        yield token, signature


def cli(request, png, work):
    with tempfile.TemporaryDirectory(dir=work) as folder:
        root = Path(folder)
        src, out = root / "input", root / "output"
        src.mkdir()
        out.mkdir()
        (src / "001.png").write_bytes(png)
        (src / "schema.json").write_bytes(encode(request["schema"]))
        if "task" in request:
            (src / "task.json").write_text(request["task"])
        result = subprocess.run(
            [
                "bwrap",
                "--unshare-all",
                "--die-with-parent",
                "--new-session",
                "--ro-bind",
                "/usr",
                "/usr",
                "--symlink",
                "usr/lib",
                "lib",
                "--symlink",
                "usr/lib64",
                "lib64",
                "--dev",
                "/dev",
                "--proc",
                "/proc",
                "--tmpfs",
                "/home",
                "--ro-bind",
                src,
                "/in",
                "--bind",
                out,
                "/out",
                "--ro-bind",
                Path(__file__).with_name("cli_double.py"),
                "/mock.py",
                "--chdir",
                "/home",
                "/usr/bin/python3",
                "-I",
                "-B",
                "/mock.py",
                *request["argv"],
            ],
            input=request.get("stdin", ""),
            text=True,
            capture_output=True,
            timeout=4,
            env={"HOME": "/home", "PATH": "/usr/bin"},
            check=True,
        )
        path = out / "result.json"
        return dict(
            stdout=result.stdout,
            file=path.read_text() if path.exists() else None,
            fresh_regular_file=path.is_file() and not path.is_symlink(),
            exit=result.returncode,
            tool="read_file",
            range_ok=True,
        )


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


class Probe(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT / "target")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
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
        # The approved pixel is [16,16,17,17) in an unscaled 72 dpi page.
        # Only the one-pixel PNG, with no text or page data, goes into the crop variant.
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
