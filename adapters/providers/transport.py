"""Bounded API transport for the explicit loopback trial profile only."""

from http.client import HTTPSConnection
from ssl import create_default_context

from .protocol import encode, require, strict


class Loopback:
    def __init__(self, port, ca, key):
        self.port = port
        self.context = create_default_context(cafile=str(ca))
        self.key = key

    def send(self, path, body, send_key):
        require(
            path
            in {"/v1/responses", "/v1/messages", "/v1/chat/completions", "/v1/jobs"},
            "target",
        )
        headers = {"Content-Type": "application/json"}
        if path == "/v1/messages":
            headers.update({"x-api-key": self.key, "anthropic-version": "2023-06-01"})
        else:
            headers["Authorization"] = "Bearer " + self.key
        if path == "/v1/jobs":
            headers["Idempotency-Key"] = send_key
        client = HTTPSConnection(
            "127.0.0.1", self.port, context=self.context, timeout=2
        )
        try:
            client.request("POST", path, encode(body), headers)
            response = client.getresponse()
            require(response.status in (200, 202), "HTTP " + str(response.status))
            data = response.read((1 << 20) + 1)
            require(
                len(data) == int(response.getheader("Content-Length", "-1")), "partial"
            )
            return strict(data)
        finally:
            client.close()
