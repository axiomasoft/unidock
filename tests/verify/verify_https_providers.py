#!/usr/bin/env python3
"""HTTPS providers verifier & opt-in live runner (E08; D00, D11, D14).

Default mode (no --live): offline local TLS verification only (0 external calls).
Live mode (--live --provider <name>): fails closed unless the corresponding
FS_TOOL_*_ENABLED=true, allowlisted host, API key env var, and USD-8 cap are set.
"""

from __future__ import annotations

import argparse
import datetime
import ipaddress
import json
import os
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from adapters.ocr.engines.tools_config import ToolsConfig
from adapters.providers.billing import BillingDiscrepancyError, BillingReconciler, usd_to_usd8
from adapters.providers.transports.transport import (
    AnthropicTransport,
    CompatibleVllmTransport,
    OpenAIResponsesTransport,
    TransportPolicy,
    VisionCanary,
)
from ops.scratch import Scratch

ROOT = Path(__file__).resolve().parents[2]
_PROVIDERS = {
    "openai_responses": (OpenAIResponsesTransport, "/v1/responses", "OPENAI_API_KEY"),
    "anthropic": (AnthropicTransport, "/v1/messages", "ANTHROPIC_API_KEY"),
    "compatible_vllm": (CompatibleVllmTransport, "/v1/chat/completions", "VLLM_API_KEY"),
}


def _self_signed(directory: Path) -> tuple[Path, Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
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


def run_offline() -> dict[str, Any]:
    seen_calls = 0

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            nonlocal seen_calls
            seen_calls += 1
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            body = json.dumps({"status": "completed", "ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Encoding", "identity")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

    with Scratch() as tmp:
        cert, key = _self_signed(Path(tmp))
        server = HTTPServer(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert), str(key))
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            policy = TransportPolicy(
                enabled=True,
                allowed_hosts=("127.0.0.1",),
                timeout_s=2.0,
                max_retries=0,
                require_zdr=True,
                cafile=str(cert),
                allow_loopback_for_tests=True,
            )
            oai = OpenAIResponsesTransport(f"https://127.0.0.1:{server.server_port}", "offline-mock", policy)
            store_true_blocked = False
            try:
                oai.send("/v1/responses", {"model": "m", "store": True}, "k-block")
            except ValueError:
                store_true_blocked = True
            res = oai.send("/v1/responses", {"model": "m", "store": False}, "k-ok")
            token, png = VisionCanary.build_challenge("VC08TEST")
            canary_ok = png.startswith(b"\x89PNG") and VisionCanary.verify_response(token, f"token={token}")
            rec = BillingReconciler(budget_usd8=usd_to_usd8("1.00"))
            rec.reserve("u1", usd_to_usd8("0.25"))
            rec.freeze("u1", reason="dispatched_unknown")
            rec.settle("u1", "inv-1", usd_to_usd8("0.20"))
            over_cap_blocked = False
            rec.reserve("u2", usd_to_usd8("0.10"))
            try:
                rec.settle("u2", "inv-2", usd_to_usd8("0.50"))
            except BillingDiscrepancyError:
                over_cap_blocked = True
            ok = (
                store_true_blocked
                and res.get("status") == "completed"
                and seen_calls == 1
                and canary_ok
                and over_cap_blocked
                and rec.summary()["discrepancies"] == 1
            )
            return {
                "schema": "e08-check/1",
                "mode": "offline-local-tls",
                "ok": ok,
                "live_calls": 0,
                "max_retries": oai.max_retries,
                "store_true_blocked": store_true_blocked,
                "local_tls_calls": seen_calls,
                "canary_ok": canary_ok,
                "usd8_over_cap_blocked": over_cap_blocked,
                "billing_summary": rec.summary(),
            }
        finally:
            server.shutdown()
            server.server_close()


def run_live(provider: str, cap_usd: str) -> dict[str, Any]:
    if provider not in _PROVIDERS:
        raise ValueError(f"unsupported_provider:{provider}")
    cfg = ToolsConfig.from_env()
    sw = cfg.get(provider)
    if not sw.enabled:
        raise SystemExit(f"Refused: tool '{provider}' is disabled in ToolsConfig / env.")
    cls, path, key_env = _PROVIDERS[provider]
    api_key = os.environ.get(key_env, "").strip()
    if not api_key:
        raise SystemExit(f"Refused: missing API key env var {key_env}.")
    if not sw.endpoint or not sw.allowed_hosts or not sw.model:
        raise SystemExit(f"Refused: configure endpoint, allowed_hosts, and model for {provider}.")

    policy = cfg.build_transport_policy(provider)
    transport = cls(sw.endpoint, api_key, policy)
    rec = BillingReconciler(budget_usd8=usd_to_usd8(cap_usd))
    rec.reserve("e08-canary-1", usd_to_usd8(cap_usd))
    token, png = VisionCanary.build_challenge()
    import base64

    b64 = base64.b64encode(png).decode("ascii")
    if provider == "openai_responses":
        body = {
            "model": sw.model,
            "store": False,
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "Read the exact code in the image."},
                        {"type": "input_image", "image_url": f"data:image/png;base64,{b64}"},
                    ],
                }
            ],
        }
    elif provider == "anthropic":
        body = {
            "model": sw.model,
            "max_tokens": 64,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": b64}},
                        {"type": "text", "text": "Read the exact code in the image."},
                    ],
                }
            ],
        }
    else:
        body = {
            "model": sw.model,
            "max_tokens": 64,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Read the exact code in the image."},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                    ],
                }
            ],
        }
    try:
        resp = transport.send(path, body, "e08-canary-1")
        raw_text = json.dumps(resp, ensure_ascii=False)
        canary_ok = VisionCanary.verify_response(token, raw_text)
        rec.freeze("e08-canary-1", reason="awaiting_invoice_reconciliation")
        return {
            "schema": "e08-live/1",
            "mode": "live-https",
            "provider": provider,
            "model": sw.model,
            "max_retries": transport.max_retries,
            "ok": canary_ok,
            "canary_verified": canary_ok,
            "billing_summary": rec.summary(),
        }
    except Exception as exc:
        rec.freeze("e08-canary-1", reason=f"dispatched_unknown:{type(exc).__name__}")
        return {
            "schema": "e08-live/1",
            "mode": "live-https",
            "provider": provider,
            "model": sw.model,
            "max_retries": transport.max_retries,
            "ok": False,
            "state": "DispatchedUnknown",
            "error": type(exc).__name__,
            "billing_summary": rec.summary(),
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="HTTPS providers offline check or opt-in live runner.")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--provider", choices=tuple(_PROVIDERS), default="openai_responses")
    parser.add_argument("--cap-usd", default="0.25")
    parser.add_argument("--report", default=None)
    args = parser.parse_args(argv)

    result = run_live(args.provider, args.cap_usd) if args.live else run_offline()
    report_rel = args.report or (
        "target/reports/https-providers-live.json" if args.live else "target/reports/https-providers-check.json"
    )
    report_path = ROOT / report_rel
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": result["ok"], "mode": result["mode"], "max_retries": result["max_retries"]}))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
