"""Hardened stdlib HTTP server exposing /v1/review/*, /v1/control/*, and optional GET / UI."""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import socketserver
import stat
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from adapters.common.review_revision import RevisionConflict, RevisionRequired
from adapters.host.review.control import ControlStore
from adapters.host.review.store import SnapshotArchiveReviewStore, sanitize_download_filename
from adapters.host.review.ui_html import render_review_ui_html

_DOC_RE = re.compile(r"^/v1/review/documents/([^/]+)$")
_RENDER_RE = re.compile(r"^/v1/review/documents/([^/]+)/pages/([0-9]+)/render$")
_OVERLAYS_RE = re.compile(r"^/v1/review/documents/([^/]+)/overlays$")
_HIDDEN_ROWS_RE = re.compile(r"^/v1/review/documents/([^/]+)/hidden-rows$")
_ORIG_RE = re.compile(r"^/v1/review/documents/([^/]+)/original$")
_AMEND_RE = re.compile(r"^/v1/review/documents/([^/]+)/amendments$")
_STATUS_RE = re.compile(r"^/v1/review/documents/([^/]+)/status$")
_CTRL_PROFILE_RE = re.compile(r"^/v1/control/providers/profiles/([^/]+)$")
_LOOPBACK_HOST_RE = re.compile(r"^(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?$", re.IGNORECASE)
_LOOPBACK_ORIGINS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_JSON_BODY = 4 * 1024 * 1024
_REQUEST_TIMEOUT_S = 60.0
_API_CSP = "default-src 'none'; frame-ancestors 'none'"


def _is_allowed_host(host_header: str | None) -> bool:
    if not host_header or not _LOOPBACK_HOST_RE.fullmatch(host_header.strip()):
        return False
    if ":" in host_header and not host_header.endswith("]"):
        _, port_str = host_header.rsplit(":", 1)
        return port_str.isdigit() and 1 <= int(port_str) <= 65535
    return True


def _is_allowed_origin(origin: str | None) -> bool:
    if not origin:
        return True
    parsed = urlparse(origin.strip())
    return parsed.scheme == "http" and (parsed.hostname or "").lower() in _LOOPBACK_ORIGINS


def _sanitize_error_code(exc: Exception, fallback: str) -> str:
    msg = str(exc).strip()
    if not msg or "/" in msg or "\\" in msg or "\n" in msg or "\r" in msg or len(msg) > 160:
        return fallback
    return msg


class ReviewRequestHandler(BaseHTTPRequestHandler):
    """Route-dispatched security-hardened handler for Review Studio and Control API."""

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(_REQUEST_TIMEOUT_S)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_security_headers(self, *, csp: str = _API_CSP) -> None:
        self.send_header("Content-Security-Policy", csp)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def _send_bytes(
        self,
        code: int,
        data: bytes,
        content_type: str,
        *,
        csp: str = _API_CSP,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self._send_security_headers(csp=csp)
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, code: int, payload: Any, *, headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(code, raw, "application/json; charset=utf-8", extra_headers=headers)

    def _check_request_guards(self, path: str, *, require_json_ct: bool) -> bool:
        srv: Any = self.server
        if not getattr(srv, "is_unix_socket", False) and not _is_allowed_host(self.headers.get("Host")):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden_host"})
            return False
        sec_fetch = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch == "cross-site":
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "cross_site_forbidden"})
            return False
        if not _is_allowed_origin(self.headers.get("Origin")):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "cross_origin_forbidden"})
            return False
        token = getattr(srv, "auth_token", None)
        if token and path != "/":
            supplied = self.headers.get("X-Unidock-Token") or ""
            if not hmac.compare_digest(supplied, token):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return False
        if require_json_ct:
            media_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "unsupported_media_type"})
                return False
        return True

    def _read_json(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length") or "0"
        length = int(raw_len)
        if length <= 0 or length > _MAX_JSON_BODY:
            raise ValueError("invalid_body_length")
        body = self.rfile.read(length)
        parsed = json.loads(body.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("body_must_be_object")
        return parsed

    def _handle_ui(self) -> None:
        nonce = secrets.token_urlsafe(16)
        token = getattr(self.server, "auth_token", None)
        html_doc = render_review_ui_html(auth_token=token, csp_nonce=nonce).encode("utf-8")
        csp = (
            f"default-src 'none'; img-src 'self' blob: data:; style-src 'nonce-{nonce}'; "
            f"script-src 'nonce-{nonce}'; connect-src 'self'; frame-ancestors 'none'; "
            f"base-uri 'none'; form-action 'none'"
        )
        self._send_bytes(HTTPStatus.OK, html_doc, "text/html; charset=utf-8", csp=csp)

    def _dispatch_get(self, path: str, qs: dict[str, list[str]]) -> bool:
        srv: Any = self.server
        store: SnapshotArchiveReviewStore = srv.review_store
        control: ControlStore = srv.control_store
        if path == "/":
            self._handle_ui()
            return True
        if path == "/v1/review/documents":
            status_vals = qs.get("status")
            fmt_vals = qs.get("fmt")
            self._send_json(
                HTTPStatus.OK,
                store.list_documents(
                    status=status_vals[0] if status_vals else None,
                    fmt=fmt_vals[0] if fmt_vals else None,
                ),
            )
            return True
        static_ctrl = {
            "/v1/control/audit": control.get_audit_summary,
            "/v1/control/providers": control.get_providers,
            "/v1/control/benchmarks/matrix": control.get_benchmark_matrix,
            "/v1/control/training/status": control.get_training_status,
            "/v1/control/storage": control.get_storage_telemetry,
        }
        if path in static_ctrl:
            self._send_json(HTTPStatus.OK, static_ctrl[path]())
            return True
        return self._dispatch_get_dynamic(path, qs, store)

    def _dispatch_get_dynamic(
        self,
        path: str,
        qs: dict[str, list[str]],
        store: SnapshotArchiveReviewStore,
    ) -> bool:
        if m := _DOC_RE.match(path):
            document = store.get_document(unquote(m.group(1)))
            tag = document.pop("revision")
            self._send_json(HTTPStatus.OK, document, headers={"ETag": tag})
            return True
        if m := _RENDER_RE.match(path):
            dpi = int((qs.get("dpi") or ["150"])[0])
            png, total_pages = store.render_page_with_meta(unquote(m.group(1)), int(m.group(2)), dpi=dpi)
            extra = {"X-Render-Pages": str(total_pages)} if total_pages is not None else None
            self._send_bytes(HTTPStatus.OK, png, "image/png", extra_headers=extra)
            return True
        if m := _OVERLAYS_RE.match(path):
            self._send_json(HTTPStatus.OK, store.get_preview_overlays(unquote(m.group(1))))
            return True
        if m := _HIDDEN_ROWS_RE.match(path):
            part = (qs.get("part") or [""])[0]
            row_start = int((qs.get("row_start") or ["-1"])[0])
            row_end = int((qs.get("row_end") or ["-1"])[0])
            offset = int((qs.get("offset") or ["0"])[0])
            limit = int((qs.get("limit") or ["500"])[0])
            self._send_json(
                HTTPStatus.OK,
                store.get_hidden_rows(
                    unquote(m.group(1)), part=part, row_start=row_start, row_end=row_end, offset=offset, limit=limit
                ),
            )
            return True
        if m := _ORIG_RE.match(path):
            raw, fname, ctype = store.read_original(unquote(m.group(1)))
            safe_name = sanitize_download_filename(fname)
            self._send_bytes(
                HTTPStatus.OK,
                raw,
                ctype,
                extra_headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
            )
            return True
        return False

    def _expected_revision(self) -> str | None:
        tags = self.headers.get_all("If-Match", [])
        if len(tags) > 1:
            raise RevisionConflict("ambiguous_review_revision")
        return tags[0] if tags else None

    def _dispatch_post(self, path: str) -> bool:
        srv: Any = self.server
        store: SnapshotArchiveReviewStore = srv.review_store
        control: ControlStore = srv.control_store
        if m := _AMEND_RE.match(path):
            body = self._read_json()
            res = store.apply_amendments(
                unquote(m.group(1)),
                body.get("edits") or (),
                reviewer=str(body.get("reviewer") or ""),
                revision=self._expected_revision(),
            )
            self._send_json(HTTPStatus.OK, res)
            return True
        if m := _STATUS_RE.match(path):
            body = self._read_json()
            if not isinstance(body.get("reviewer"), str):
                raise ValueError("reviewer_required")
            res = store.set_status(
                unquote(m.group(1)),
                str(body.get("status") or ""),
                reviewer=str(body.get("reviewer") or ""),
                notes=str(body.get("notes") or ""),
                review_scope=body.get("review_scope", "unspecified"),
                revision=self._expected_revision(),
                allow_with_discrepancies=body.get("allow_with_discrepancies") is True,
            )
            self._send_json(HTTPStatus.OK, res)
            return True
        if m := _CTRL_PROFILE_RE.match(path):
            self._send_json(HTTPStatus.OK, control.update_profile(unquote(m.group(1)), self._read_json()))
            return True
        if path == "/v1/control/providers/settings":
            self._send_json(HTTPStatus.OK, control.update_settings(self._read_json()))
            return True
        if path == "/v1/control/benchmarks/matrix/run":
            self._send_json(HTTPStatus.OK, control.run_benchmark_matrix(self._read_json()))
            return True
        return False

    def _run_guarded(self, handler_fn: Any, *, path: str, require_json_ct: bool) -> None:
        if not self._check_request_guards(path, require_json_ct=require_json_ct):
            return
        try:
            if not handler_fn():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        except FileNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": _sanitize_error_code(exc, "not_found")})
        except RevisionRequired as exc:
            self._send_json(HTTPStatus.PRECONDITION_REQUIRED, {"error": str(exc)})
        except RevisionConflict as exc:
            self._send_json(HTTPStatus.PRECONDITION_FAILED, {"error": str(exc)})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": _sanitize_error_code(exc, "bad_request")})
        except Exception:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal_server_error"})

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        self._run_guarded(
            lambda: self._dispatch_get(parsed.path, parse_qs(parsed.query)),
            path=parsed.path,
            require_json_ct=False,
        )

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        self._run_guarded(
            lambda: self._dispatch_post(path),
            path=path,
            require_json_ct=True,
        )


class ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def finish_request(self, request: Any, client_address: Any) -> None:
        super().finish_request(request, ("127.0.0.1", 0))


def _prepare_unix_socket(sock_path: Path) -> None:
    if sock_path.is_symlink():
        raise ValueError("unix_socket_symlink_forbidden")
    if sock_path.exists():
        st = sock_path.lstat()
        if not stat.S_ISSOCK(st.st_mode):
            raise ValueError("unix_socket_path_not_socket")
        sock_path.unlink()
    sock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)


def create_review_server(
    store: SnapshotArchiveReviewStore,
    *,
    control: ControlStore | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    unix_socket: Path | None = None,
    auth_token: str | None = None,
) -> ThreadingHTTPServer | ThreadingUnixHTTPServer:
    eff_control = control if control is not None else ControlStore(store)
    eff_token = auth_token if auth_token is not None else (os.environ.get("UNIDOCK_REVIEW_TOKEN") or None)
    if unix_socket is not None:
        sock_path = Path(unix_socket)
        _prepare_unix_socket(sock_path)
        old_umask = os.umask(0o177)
        try:
            server: Any = ThreadingUnixHTTPServer(str(sock_path), ReviewRequestHandler)
        finally:
            os.umask(old_umask)
        sock_path.chmod(0o600)
        server.review_store = store
        server.control_store = eff_control
        server.auth_token = eff_token
        server.is_unix_socket = True
        return server
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"review_server_must_bind_loopback:{host}")
    server = ThreadingHTTPServer((host, port), ReviewRequestHandler)
    server.review_store = store
    server.control_store = eff_control
    server.auth_token = eff_token
    server.is_unix_socket = False
    return server
