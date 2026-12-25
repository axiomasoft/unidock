"""Tests for Stage 20.6: HTTPS model transports (T-01..T-10), VisionCanary, and USD-8 billing."""
from __future__ import annotations

import datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import ssl
import threading
import unittest

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import ipaddress

from adapters.providers.billing import (
    BillingDiscrepancyError,
    BillingReconciler,
    PriceCard,
    usd8_to_usd,
    usd_to_usd8,
)
from adapters.providers.transports.transport import (
    AnthropicTransport,
    CompatibleVllmTransport,
    OpenAIResponsesTransport,
    TransportPolicy,
    VisionCanary,
    is_forbidden_ip,
)
from ops.scratch import Scratch


def _self_signed_cert(directory: Path) -> tuple[Path, Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "cert.pem"
    key_path = directory / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


class ProviderTransportsTests(unittest.TestCase):
    def test_t01_policy_ssrf_and_max_retries_zero(self) -> None:
        with self.assertRaisesRegex(ValueError, "max_retries_must_be_zero"):
            TransportPolicy(enabled=True, allowed_hosts=("api.openai.com",), max_retries=1)
        with self.assertRaisesRegex(ValueError, "transport_disabled"):
            OpenAIResponsesTransport("https://api.openai.com", "k", TransportPolicy())
        for ip in (
            "127.0.0.1",
            "10.0.0.1",
            "100.64.0.1",
            "169.254.169.254",
            "::ffff:127.0.0.1",
            "::a00:1",
            "64:ff9b::a00:1",
            "100::1",
            "2001::1",
            "2002:a00:1::1",
        ):
            self.assertTrue(is_forbidden_ip(ip), ip)
        self.assertFalse(is_forbidden_ip("8.8.8.8"))
        self.assertFalse(is_forbidden_ip("2606:4700:4700::1111"))

    def test_t02_to_t10_https_matrix_against_local_tls(self) -> None:
        seen: list[tuple[str, dict, dict]] = []
        mode = {"status": 200, "encoding": "identity", "body": None, "truncate": False}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                seen.append((self.path, dict(self.headers), json.loads(raw)))
                if mode["status"] in (301, 307):
                    self.send_response(mode["status"])
                    self.send_header("Location", "https://evil.example/steal")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = (
                    mode["body"]
                    if mode["body"] is not None
                    else json.dumps({"status": "completed", "path": self.path}).encode()
                )
                self.send_response(mode["status"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Encoding", mode["encoding"])
                self.send_header("Content-Length", str(len(body) + (10 if mode["truncate"] else 0)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                return None

        with Scratch() as tmp:
            cert, key = _self_signed_cert(Path(tmp))
            server = HTTPServer(("127.0.0.1", 0), Handler)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(str(cert), str(key))
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"https://127.0.0.1:{server.server_port}"
                policy = TransportPolicy(
                    enabled=True,
                    allowed_hosts=("127.0.0.1",),
                    timeout_s=2.0,
                    max_response_bytes=4096,
                    max_retries=0,
                    cafile=str(cert),
                    allow_loopback_for_tests=True,
                )
                oai = OpenAIResponsesTransport(base, "sk-test", policy)
                # T-03: store=True rejected before sending.
                with self.assertRaisesRegex(ValueError, "store_must_be_false"):
                    oai.send("/v1/responses", {"model": "m", "store": True}, "k1")
                self.assertEqual(len(seen), 0)

                # T-04: valid Responses call with store=False and identity encoding.
                res = oai.send("/v1/responses", {"model": "m", "store": False}, "k2")
                self.assertEqual(res["status"], "completed")
                self.assertEqual(seen[-1][1]["Accept-Encoding"], "identity")

                # T-06: Anthropic headers.
                ant = AnthropicTransport(base, "ak-test", policy)
                ant.send("/v1/messages", {"model": "claude"}, "k3")
                self.assertEqual(seen[-1][1]["x-api-key"], "ak-test")
                self.assertEqual(seen[-1][1]["anthropic-version"], "2023-06-01")

                # T-07: Compatible/vLLM.
                vllm = CompatibleVllmTransport(base, "vk-test", policy)
                vllm.send("/v1/chat/completions", {"model": "qwen"}, "k4")
                self.assertEqual(seen[-1][0], "/v1/chat/completions")

                # T-08: redirect rejected (no follow).
                mode["status"] = 307
                with self.assertRaisesRegex(ValueError, "HTTP 307"):
                    oai.send("/v1/responses", {"model": "m", "store": False}, "k5")

                # T-09: compressed response rejected.
                mode.update(status=200, encoding="gzip")
                with self.assertRaisesRegex(ValueError, "unexpected_content_encoding"):
                    oai.send("/v1/responses", {"model": "m", "store": False}, "k6")

                # T-10: partial/truncated response & oversized response rejected.
                mode.update(status=200, encoding="identity", truncate=True)
                with self.assertRaisesRegex(ValueError, "partial"):
                    oai.send("/v1/responses", {"model": "m", "store": False}, "k7")
                mode.update(truncate=False, body=b"x" * 5000)
                with self.assertRaisesRegex(ValueError, "response_too_large"):
                    oai.send("/v1/responses", {"model": "m", "store": False}, "k8")
            finally:
                server.shutdown()
                server.server_close()

    def test_t05_vision_canary_and_usd8_billing(self) -> None:
        token, png = VisionCanary.build_challenge("VC9988AA")
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(VisionCanary.verify_response(token, f"Found {token} in image"))
        self.assertFalse(VisionCanary.verify_response(token, "no token here"))

        self.assertEqual(usd8_to_usd(usd_to_usd8("1.23456789")), Decimal("1.23456789"))
        unknown = PriceCard(None, 500_000)
        self.assertIsNone(unknown.estimate_usd8(1000, 1000))

        rec = BillingReconciler(budget_usd8=usd_to_usd8("1.00"))
        rec.reserve("a1", usd_to_usd8("0.40"))
        rec.reserve("a2", usd_to_usd8("0.30"))
        rec.reserve("p1", usd_to_usd8("0.50"), probe=True)  # probe separated from prod budget
        rec.freeze("a2", reason="timeout")
        self.assertEqual(rec.frozen_usd8(), usd_to_usd8("0.30"))

        rec.settle("a1", "inv-1", usd_to_usd8("0.25"))
        rec.settle("a1", "inv-1", usd_to_usd8("0.25"))  # idempotent
        self.assertEqual(rec.remaining_usd8(), usd_to_usd8("0.45"))
        with self.assertRaises(BillingDiscrepancyError):
            rec.settle("a1", "inv-2", usd_to_usd8("0.26"))
        with self.assertRaises(BillingDiscrepancyError):
            rec.settle("a2", "inv-3", usd_to_usd8("0.50"))
        # Locked discrepancy cannot be overwritten by a subsequent valid settle.
        with self.assertRaises(BillingDiscrepancyError):
            rec.settle("a2", "inv-4", usd_to_usd8("0.10"))
        self.assertEqual(rec.summary()["discrepancies"], 2)

        with self.assertRaises(TypeError):
            rec.reserve("bad-float", 10.5)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            rec.reserve("bad-bool", True)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            usd_to_usd8(0.1)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
