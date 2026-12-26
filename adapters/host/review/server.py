"""Stdlib HTTP server exposing /v1/review/*, /v1/control/*, and optional GET / UI."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import socketserver
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from adapters.host.review.control import ControlStore
from adapters.host.review.store import SnapshotArchiveReviewStore
from adapters.host.review.ui_html import REVIEW_UI_HTML

_DOC_RE = re.compile(r"^/v1/review/documents/([^/]+)$")
_RENDER_RE = re.compile(r"^/v1/review/documents/([^/]+)/pages/([0-9]+)/render$")
_ORIG_RE = re.compile(r"^/v1/review/documents/([^/]+)/original$")
_AMEND_RE = re.compile(r"^/v1/review/documents/([^/]+)/amendments$")
_STATUS_RE = re.compile(r"^/v1/review/documents/([^/]+)/status$")
_CTRL_PROFILE_RE = re.compile(r"^/v1/control/providers/profiles/([^/]+)$")
_MAX_JSON_BODY = 4 * 1024 * 1024


def _make_handler(
    store: SnapshotArchiveReviewStore,
    control: ControlStore,
) -> type[BaseHTTPRequestHandler]:
    class ReviewHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > _MAX_JSON_BODY:
                raise ValueError("invalid_body_length")
            body = self.rfile.read(length)
            parsed = json.loads(body.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("body_must_be_object")
            return parsed

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                if path == "/":
                    raw = REVIEW_UI_HTML.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if path == "/v1/review/documents":
                    status = (qs.get("status") or [None])[0]
                    fmt = (qs.get("fmt") or [None])[0]
                    self._send_json(HTTPStatus.OK, store.list_documents(status=status, fmt=fmt))
                    return
                m = _DOC_RE.match(path)
                if m:
                    self._send_json(HTTPStatus.OK, store.get_document(unquote(m.group(1))))
                    return
                m = _RENDER_RE.match(path)
                if m:
                    dpi = int((qs.get("dpi") or ["150"])[0])
                    png = store.render_page_png(unquote(m.group(1)), int(m.group(2)), dpi=dpi)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(png)))
                    self.end_headers()
                    self.wfile.write(png)
                    return
                m = _ORIG_RE.match(path)
                if m:
                    raw, fname, ctype = store.read_original(unquote(m.group(1)))
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if path == "/v1/control/audit":
                    self._send_json(HTTPStatus.OK, control.get_audit_summary())
                    return
                if path == "/v1/control/providers":
                    self._send_json(HTTPStatus.OK, control.get_providers())
                    return
                if path == "/v1/control/benchmarks/matrix":
                    self._send_json(HTTPStatus.OK, control.get_benchmark_matrix())
                    return
                if path == "/v1/control/training/status":
                    self._send_json(HTTPStatus.OK, control.get_training_status())
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                m = _AMEND_RE.match(path)
                if m:
                    body = self._read_json()
                    res = store.apply_amendments(
                        unquote(m.group(1)),
                        body.get("edits") or (),
                        reviewer=str(body.get("reviewer") or ""),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return
                m = _STATUS_RE.match(path)
                if m:
                    body = self._read_json()
                    res = store.set_status(
                        unquote(m.group(1)),
                        str(body.get("status") or ""),
                        reviewer=str(body.get("reviewer") or ""),
                        notes=str(body.get("notes") or ""),
                        allow_with_discrepancies=bool(body.get("allow_with_discrepancies", False)),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return
                m = _CTRL_PROFILE_RE.match(path)
                if m:
                    body = self._read_json()
                    self._send_json(HTTPStatus.OK, control.update_profile(unquote(m.group(1)), body))
                    return
                if path == "/v1/control/providers/settings":
                    body = self._read_json()
                    self._send_json(HTTPStatus.OK, control.update_settings(body))
                    return
                if path == "/v1/control/benchmarks/matrix/run":
                    body = self._read_json()
                    self._send_json(HTTPStatus.OK, control.run_benchmark_matrix(body))
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})

    return ReviewHandler


class ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def finish_request(self, request: Any, client_address: Any) -> None:
        self.RequestHandlerClass(request, ("127.0.0.1", 0), self)


def create_review_server(
    store: SnapshotArchiveReviewStore,
    *,
    control: ControlStore | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    unix_socket: Path | None = None,
) -> ThreadingHTTPServer | ThreadingUnixHTTPServer:
    eff_control = control if control is not None else ControlStore(store)
    handler = _make_handler(store, eff_control)
    if unix_socket is not None:
        sock_path = Path(unix_socket)
        if sock_path.exists():
            sock_path.unlink()
        sock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        server = ThreadingUnixHTTPServer(str(sock_path), handler)
        sock_path.chmod(0o600)
        return server
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError(f"review_server_must_bind_loopback:{host}")
    return ThreadingHTTPServer((host, port), handler)
