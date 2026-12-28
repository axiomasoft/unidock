"""API transports: loopback trial profile + SSRF-hardened HTTPS transports (D00, D11, D14)."""

from __future__ import annotations

import io
import ipaddress
import secrets
import socket
import ssl
from dataclasses import dataclass
from http.client import HTTPSConnection
from typing import Any
from urllib.parse import urlparse

from ..protocol import encode, require, strict

_FORBIDDEN_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::/96"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
    ipaddress.ip_network("100::/64"),
    ipaddress.ip_network("2001::/23"),
    ipaddress.ip_network("2001:db8::/32"),
    ipaddress.ip_network("2002::/16"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
)


def is_forbidden_ip(ip_str: str) -> bool:
    addr = ipaddress.ip_address(ip_str)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (not addr.is_global) or any(addr in net for net in _FORBIDDEN_NETS)


@dataclass(frozen=True)
class TransportPolicy:
    """Explicit opt-in HTTPS transport policy with mandatory max_retries == 0 (D07)."""

    enabled: bool = False
    allowed_hosts: tuple[str, ...] = ()
    timeout_s: float = 30.0
    max_response_bytes: int = 2 << 20
    max_retries: int = 0
    require_zdr: bool = True
    cafile: str | None = None
    allow_loopback_for_tests: bool = False

    def __post_init__(self) -> None:
        require(self.max_retries == 0, "max_retries_must_be_zero")
        require(0 < self.timeout_s <= 600, "invalid_timeout")
        require(self.max_response_bytes > 0, "invalid_max_response_bytes")


class Loopback:
    """Bounded API transport for the explicit loopback trial profile only."""

    def __init__(self, port: int, ca: Any, key: str, *, max_response_bytes: int = TransportPolicy.max_response_bytes):
        self.port = port
        self.context = ssl.create_default_context(cafile=str(ca))
        self.key = key
        self.max_response_bytes = max_response_bytes

    def send(self, path: str, body: dict[str, Any], send_key: str) -> Any:
        require(
            path in {"/v1/responses", "/v1/messages", "/v1/chat/completions", "/v1/jobs"},
            "target",
        )
        headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
        if path == "/v1/messages":
            headers.update({"x-api-key": self.key, "anthropic-version": "2023-06-01"})
        else:
            headers["Authorization"] = "Bearer " + self.key
        if path == "/v1/jobs":
            headers["Idempotency-Key"] = send_key
        client = HTTPSConnection("127.0.0.1", self.port, context=self.context, timeout=2)
        try:
            client.request("POST", path, encode(body), headers)
            response = client.getresponse()
            require(response.status in (200, 202), "HTTP " + str(response.status))
            data = response.read(self.max_response_bytes + 1)
            require(len(data) <= self.max_response_bytes, "response_too_large")
            require(len(data) == int(response.getheader("Content-Length", "-1")), "partial")
            return strict(data)
        finally:
            client.close()


class _PinnedHTTPSConnection(HTTPSConnection):
    def __init__(self, pinned_ip: str, sni_host: str, port: int, *, context: ssl.SSLContext, timeout: float):
        super().__init__(pinned_ip, port=port, timeout=timeout, context=context)
        self._pinned_ip = pinned_ip
        self._sni_host = sni_host
        self._tls_context = context

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._tls_context.wrap_socket(raw_sock, server_hostname=self._sni_host)
        except BaseException:
            raw_sock.close()
            raise


class HttpsTransport:
    """Single-attempt SSRF-safe HTTPS transport with DNS pinning, ZDR enforcement, and prefix preservation."""

    allowed_paths: frozenset[str] = frozenset({"/v1/responses", "/v1/messages", "/v1/chat/completions"})
    max_retries: int = 0

    def __init__(self, base_url: str, key: str, policy: TransportPolicy) -> None:
        require(policy.enabled is True, "transport_disabled")
        parsed = urlparse(base_url)
        hostname = parsed.hostname
        if (
            parsed.scheme != "https"
            or hostname is None
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("invalid_endpoint")
        host = hostname.lower().rstrip(".")
        allowed = {h.lower().rstrip(".") for h in policy.allowed_hosts}
        require(host in allowed, "host_not_allowlisted")
        self.base_url = base_url.rstrip("/")
        self._base_path = parsed.path.rstrip("/")
        self.host = host
        self.port = parsed.port or 443
        self.key = key
        self.policy = policy
        self.context = ssl.create_default_context(cafile=policy.cafile)

    def _pin_ip(self) -> str:
        infos = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        require(bool(infos), "dns_empty")
        chosen: str | None = None
        for info in infos:
            ip_str = str(info[4][0])
            ip_obj = ipaddress.ip_address(ip_str)
            if not (self.policy.allow_loopback_for_tests and ip_obj.is_loopback):
                require(not is_forbidden_ip(ip_str), "forbidden_ip")
            if chosen is None:
                chosen = ip_str
        if chosen is None:
            raise RuntimeError("dns_empty")
        return chosen

    def _headers(self, path: str, send_key: str) -> dict[str, str]:
        del path
        return {
            "Host": self.host if self.port == 443 else f"{self.host}:{self.port}",
            "Content-Type": "application/json",
            "Accept-Encoding": "identity",
            "Authorization": f"Bearer {self.key}",
            "Idempotency-Key": send_key,
        }

    def _validate_path(self, path: str) -> None:
        require(path in self.allowed_paths, "target")

    def _validate_body(self, path: str, body: dict[str, Any]) -> None:
        self._validate_path(path)
        require(isinstance(body, dict), "invalid_body")
        if self.policy.require_zdr:
            require(body.get("store") is not True, "zdr_store_forbidden")
            require(not body.get("retain_data") and not body.get("log_request"), "zdr_retention_forbidden")

    def send(self, path: str, body: dict[str, Any], send_key: str) -> dict[str, Any]:
        self._validate_body(path, body)
        pinned_ip = self._pin_ip()
        headers = self._headers(path, send_key)
        payload = encode(body)
        req_path = f"{self._base_path}{path}"
        conn = _PinnedHTTPSConnection(
            pinned_ip,
            self.host,
            self.port,
            context=self.context,
            timeout=self.policy.timeout_s,
        )
        try:
            conn.request("POST", req_path, payload, headers)
            resp = conn.getresponse()
            # Never follow redirects (D00 / T-02).
            require(resp.status in (200, 201), f"HTTP {resp.status}")
            enc = (resp.getheader("Content-Encoding") or "identity").lower()
            require(enc == "identity", "unexpected_content_encoding")
            declared = resp.getheader("Content-Length")
            if declared is not None:
                decl_len = int(declared)
                require(0 <= decl_len <= self.policy.max_response_bytes, "response_too_large")
            data = resp.read(self.policy.max_response_bytes + 1)
            require(len(data) <= self.policy.max_response_bytes, "response_too_large")
            if declared is not None:
                require(len(data) == int(declared), "partial")
            return strict(data)
        finally:
            conn.close()


class OpenAIResponsesTransport(HttpsTransport):
    """OpenAI Responses API transport enforcing store=false and ZDR (D00, D11)."""

    allowed_paths = frozenset({"/v1/responses"})

    def _validate_body(self, path: str, body: dict[str, Any]) -> None:
        self._validate_path(path)
        require(isinstance(body, dict) and body.get("store") is False, "store_must_be_false")
        super()._validate_body(path, body)


class AnthropicTransport(HttpsTransport):
    """Anthropic Messages API transport with x-api-key and anthropic-version headers."""

    allowed_paths = frozenset({"/v1/messages"})
    anthropic_version = "2023-06-01"

    def _headers(self, path: str, send_key: str) -> dict[str, str]:
        del path
        return {
            "Host": self.host if self.port == 443 else f"{self.host}:{self.port}",
            "Content-Type": "application/json",
            "Accept-Encoding": "identity",
            "x-api-key": self.key,
            "anthropic-version": self.anthropic_version,
            "Idempotency-Key": send_key,
        }


class CompatibleVllmTransport(HttpsTransport):
    """OpenAI-compatible / vLLM chat completions transport with max_retries=0."""

    allowed_paths = frozenset({"/v1/chat/completions"})


class GeminiTransport(HttpsTransport):
    """Gemini HTTPS transport with x-goog-api-key header and strict path allowlist."""

    allowed_paths = frozenset({"/v1beta/models"})

    def _headers(self, path: str, send_key: str) -> dict[str, str]:
        del path
        return {
            "Host": self.host if self.port == 443 else f"{self.host}:{self.port}",
            "Content-Type": "application/json",
            "Accept-Encoding": "identity",
            "x-goog-api-key": self.key,
            "Idempotency-Key": send_key,
        }


class VisionCanary:
    """T-05 vision canary verifying the endpoint reads pixels rather than echoing prompt text."""

    @staticmethod
    def build_challenge(token: str | None = None) -> tuple[str, bytes]:
        secret = token or f"VC{secrets.token_hex(4).upper()}"
        from PIL import Image, ImageDraw

        img = Image.new("RGB", (260, 80), "white")
        draw = ImageDraw.Draw(img)
        draw.text((20, 28), secret, fill="black")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return secret, buf.getvalue()

    @staticmethod
    def verify_response(expected_token: str, returned_text: str | None) -> bool:
        if not isinstance(returned_text, str):
            return False
        return expected_token in returned_text.strip()
