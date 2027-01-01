"""Hardened Unix-socket OCR worker server and method.lock verifier."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import socket
import stat
import struct
import subprocess
import threading
import time
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from adapters.ocr.engines.model_loader import ModelBundleLoader, ModelLoadPolicy, ReloadableModelBundle
from adapters.ocr.engines.registry import EngineRegistry, default_registry
from adapters.ocr.service.local_table import MAX_RESPONSE_BYTES
from adapters.ocr.service.model_runtime import ocr_method, pinned_models
from adapters.ocr.service.page_pipeline import observe_page
from adapters.ocr.service.page_prep import ROOT, worker
from ops.scratch import Scratch

_LOG = logging.getLogger(__name__)
MAX_RECENT_REQUESTS = 1024
LOCK = Path(__file__).resolve().parents[3] / "engines/ocr/method.lock"
FRAME = 1 << 20
DEFAULT_MAX_OCR_PAGES = 32
HARD_MAX_OCR_PAGES = 100_000
DEFAULT_REQUEST_DEADLINE_S = 38.0
DEFAULT_SOCKET_BACKLOG = 16
_PEERCRED_FMT = "iII"
_PEERCRED_SIZE = struct.calcsize(_PEERCRED_FMT)


def request_deadline_s_from_env(default: float = DEFAULT_REQUEST_DEADLINE_S) -> float:
    raw = os.environ.get("FS_OCR_REQUEST_DEADLINE_S")
    if raw is None or not raw.strip():
        return default
    val = float(raw)
    worker.require(1.0 <= val <= 300.0, "request_deadline_s")
    return val


def prepare_socket_path(sock_path: Path, *, cleanup_stale_socket: bool = True) -> None:
    """Reject symlinks and unlink stale sockets owned by the current effective UID."""
    worker.require(not sock_path.is_symlink(), "socket_symlink_forbidden")
    if not sock_path.exists():
        return
    if not cleanup_stale_socket:
        return
    st = os.lstat(sock_path)
    worker.require(stat.S_ISSOCK(st.st_mode), "socket_path_not_socket")
    worker.require(st.st_uid == os.geteuid(), "socket_path_wrong_owner")
    sock_path.unlink()


def _init_model_bundle(
    *,
    model_bundle=None,
    registry_root: Path | str | None = None,
    model_load_policy: ModelLoadPolicy | None = None,
):
    if model_bundle is not None:
        return model_bundle
    if registry_root is None:
        return None
    reloadable = ReloadableModelBundle(ModelBundleLoader(registry_root, policy=model_load_policy))
    # Fail-closed startup validation before binding the socket.
    reloadable.get()
    return reloadable


def max_ocr_pages() -> int:
    raw = os.environ.get("FS_OCR_MAX_PAGES")
    if raw is None:
        return DEFAULT_MAX_OCR_PAGES
    value = int(raw)
    worker.require(1 <= value <= HARD_MAX_OCR_PAGES, "max_pages")
    return value


def allowed_peer_uids(explicit: frozenset[int] | None = None) -> frozenset[int]:
    """Return accepted SO_PEERCRED UIDs (explicit override, FS_OCR_ALLOWED_UIDS env, or {euid, 33})."""
    if explicit is not None:
        return explicit
    raw = os.environ.get("FS_OCR_ALLOWED_UIDS")
    if raw is not None and raw.strip():
        uids: set[int] = set()
        for part in raw.split(","):
            tok = part.strip()
            if not tok:
                continue
            val = int(tok)
            worker.require(0 <= val <= 0xFFFFFFFF, "invalid_allowed_uid")
            uids.add(val)
        worker.require(bool(uids), "empty_allowed_uids")
        return frozenset(uids)
    return frozenset({os.geteuid(), 33})


def unpack_peercred(raw_cred: bytes) -> tuple[int, int, int]:
    """Unpack Linux struct ucred (pid_t i, uid_t I, gid_t I) without signed UID overflow."""
    worker.require(len(raw_cred) >= _PEERCRED_SIZE, "peercred_size")
    pid, uid, gid = struct.unpack(_PEERCRED_FMT, raw_cred[:_PEERCRED_SIZE])
    return pid, uid, gid


def verify() -> str:
    for root, lock in ((ROOT, LOCK), (worker.WORK, worker.ENGINE / "control.lock")):
        for line in lock.read_text().splitlines():
            digest, name = line.split()
            worker.require(worker.sha((root / name).read_bytes()) == digest, "profile mismatch")
    worker.require(worker.ACTIVE.name == "best", "unregistered model")
    worker.ACTIVE.check()
    return worker.sha(LOCK.read_bytes())


@dataclass(frozen=True)
class RequestTotals:
    calls: int = 0
    errors: int = 0
    bytes: int = 0
    peak_kib: int = 0
    engine_cpu_s: Decimal = Decimal(0)


class RequestStats(list[dict]):
    """One writer publishes immutable totals independently of recent history."""

    def __init__(self) -> None:
        super().__init__()
        self.totals = RequestTotals()

    def append(self, entry: dict, /) -> None:
        _record(self, entry)

    def update_totals(self, entry: dict) -> None:
        prev = self.totals
        self.totals = RequestTotals(
            calls=prev.calls + 1,
            errors=prev.errors + int("error" in entry),
            bytes=prev.bytes + entry.get("bytes", 0),
            peak_kib=max(prev.peak_kib, entry.get("peak_kib", 0)),
            engine_cpu_s=prev.engine_cpu_s + Decimal(str(entry.get("engine_cpu_s", 0))),
        )


def _record(stats: list[dict], entry: dict) -> None:
    """Also bound the ordinary list accepted by the standalone handle()."""
    if isinstance(stats, RequestStats):
        stats.update_totals(entry)
    list.append(stats, entry)
    if len(stats) > MAX_RECENT_REQUESTS:
        del stats[:-MAX_RECENT_REQUESTS]


def _read_operators(sock, stream, request, deadline):
    if "operator_bytes" not in request and "operator_sha" not in request:
        return
    size = request.pop("operator_bytes", None)
    proof = request.pop("operator_sha", None)
    worker.require(
        request.get("wire_version") == 2
        and "operators" not in request
        and type(size) is int
        and 0 < size <= FRAME
        and isinstance(proof, str),
        "operator_frame",
    )
    payload = bytearray()
    while len(payload) < size:
        remaining = deadline - time.monotonic()
        worker.require(remaining > 0, "operator_timeout")
        sock.settimeout(min(remaining, 4.0))
        chunk = stream.read1(size - len(payload))
        worker.require(bool(chunk), "truncated_operators")
        payload.extend(chunk)
    worker.require(
        time.monotonic() <= deadline and len(payload) == size and worker.sha(bytes(payload)) == proof, "operator_digest"
    )
    ops = json.loads(payload, object_pairs_hook=worker.unique)
    worker.require(isinstance(ops, dict), "operator_summary")
    request["operators"] = ops


def handle(
    sock,
    method,
    stats,
    *,
    request_deadline_s: float = DEFAULT_REQUEST_DEADLINE_S,
    registry: EngineRegistry | None = None,
    model_bundle=None,
    registry_root: Path | str | None = None,
    model_load_policy: ModelLoadPolicy | None = None,
) -> None:
    start = time.monotonic()
    deadline = start + max(0.1, float(request_deadline_s))
    sock.settimeout(min(4.0, max(0.1, deadline - time.monotonic())))
    sock.sendall(bytes.fromhex(method))
    with sock.makefile("rb") as stream:
        raw_hdr = stream.read(4)
        worker.require(len(raw_hdr) == 4, "request")
        (size,) = struct.unpack(">I", raw_hdr)
        worker.require(0 < size <= 32768, "request")
        raw_req = stream.read(size)
        worker.require(len(raw_req) == size, "request")
        request = json.loads(raw_req, object_pairs_hook=worker.unique)
        worker.require(
            isinstance(request, dict)
            and request.get("method") == method
            and all(type(request.get(key)) is int for key in ("v", "bytes", "page"))
            and request["v"] == 1
            and 0 < request["bytes"] <= worker.PDF_INPUT_LIMIT
            and 1 <= request["page"] <= max_ocr_pages()
            and isinstance(request.get("sha"), str)
            and "object" in request
            and "rotate" in request
            and isinstance(request.get("images"), list)
            and all(isinstance(pair, list) for pair in request["images"]),
            "method",
        )
        wire_version = request.get("wire_version", 2)
        worker.require(type(wire_version) is int and wire_version in (1, 2), "wire_version")
        _read_operators(sock, stream, request, deadline)
        with worker.capture_stats() as req_stats, Scratch() as tmp:
            path = Path(tmp) / "source.pdf"
            worker.stream_pdf_to_path(
                stream,
                request["bytes"],
                path,
                request["sha"],
                deadline=deadline,
            )
            rows = list(
                observe_page(
                    path,
                    request,
                    wire_version=wire_version,
                    registry=registry,
                    model_bundle=model_bundle,
                    registry_root=registry_root,
                    model_load_policy=model_load_policy,
                ).records
            )
        frame = worker.encode(dict(request=request, records=rows))
        worker.require(len(frame) <= MAX_RESPONSE_BYTES, "response")
        if request.get("chunked"):
            for offset in range(0, len(frame), FRAME):
                chunk = frame[offset : offset + FRAME]
                sock.sendall(struct.pack(">I", len(chunk)) + chunk)
            sock.sendall(struct.pack(">I", 0))
        else:
            sock.sendall(struct.pack(">I", len(frame)) + frame)
        _record(
            stats,
            dict(
                page=request["page"],
                seconds=round(time.monotonic() - start, 3),
                bytes=len(frame),
                records=len(rows),
                engine_cpu_s=sum(w.get("cpu_s", 0) for w in req_stats),
                peak_kib=max((w["rss_kib"] for w in req_stats), default=0),
            ),
        )


@contextmanager
def serve(
    path,
    *,
    group_shared: bool = False,
    allowed_uids: frozenset[int] | None = None,
    request_deadline_s: float | None = None,
    registry: EngineRegistry | None = None,
    model_bundle=None,
    registry_root: Path | str | None = None,
    model_load_policy: ModelLoadPolicy | None = None,
    backlog: int = DEFAULT_SOCKET_BACKLOG,
    cleanup_stale_socket: bool = True,
):
    fingerprint = os.environ.get("FS_OCR_MODEL_SHA", "")
    method = ocr_method(verify(), fingerprint)
    accepted_uids = allowed_peer_uids(allowed_uids)
    eff_deadline = request_deadline_s_from_env() if request_deadline_s is None else float(request_deadline_s)
    eff_bundle = _init_model_bundle(
        model_bundle=model_bundle,
        registry_root=registry_root,
        model_load_policy=model_load_policy,
    )
    pinned_models(eff_bundle, fingerprint)
    shared_registry = registry if registry is not None else default_registry(eslav_enabled=True)
    sock_path = Path(path)
    prepare_socket_path(sock_path, cleanup_stale_socket=cleanup_stale_socket)
    stop = threading.Event()
    stats = RequestStats()
    with socket.socket(socket.AF_UNIX) as server:
        mask = 0o117 if group_shared else 0o177
        old_umask = os.umask(mask)
        try:
            server.bind(str(sock_path))
        finally:
            os.umask(old_umask)
        os.chmod(sock_path, 0o660 if group_shared else 0o600)
        server.listen(max(1, int(backlog)))
        server.settimeout(0.2)

        def loop() -> None:
            while not stop.is_set():
                try:
                    sock, _ = server.accept()
                except TimeoutError:
                    continue
                with sock:
                    try:
                        raw_cred = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEERCRED_SIZE)
                        _, uid, _ = unpack_peercred(raw_cred)
                        worker.require(uid in accepted_uids, "peer")
                        handle(
                            sock,
                            method,
                            stats,
                            request_deadline_s=eff_deadline,
                            registry=shared_registry,
                            model_bundle=pinned_models(eff_bundle, fingerprint),
                        )
                    except (OSError, ValueError, subprocess.SubprocessError) as error:
                        stats.append(dict(error=type(error).__name__))
                    except Exception:
                        # Keep accepting requests after a fault. Never log document data.
                        _LOG.error("ocr stage=socket reason=internal_error")
                        stats.append(dict(error="internal_error"))

        thread = threading.Thread(target=loop)
        thread.start()
        try:
            yield stats
        finally:
            stop.set()
            thread.join()
            if sock_path.exists() and not sock_path.is_symlink():
                try:
                    st = os.lstat(sock_path)
                    if stat.S_ISSOCK(st.st_mode) and st.st_uid == os.geteuid():
                        sock_path.unlink()
                except OSError:
                    pass


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Hardened CPU-only Unix-socket OCR worker daemon.")
    parser.add_argument("--socket", default=os.environ.get("FS_OCR_SOCKET", "/ocr-ipc/ocr.sock"))
    parser.add_argument("--group-shared", action="store_true", default=False)
    parser.add_argument("--allowed-uids", default=os.environ.get("FS_OCR_ALLOWED_UIDS"))
    parser.add_argument("--deadline-s", type=float, default=None)
    parser.add_argument("--registry-root", default=os.environ.get("FS_MODEL_REGISTRY_ROOT"))
    parser.add_argument(
        "--allow-synthetic-shadow",
        action="store_true",
        default=os.environ.get("FS_MODEL_ALLOW_SYNTHETIC_SHADOW", "").strip().lower() in ("1", "true", "yes"),
    )
    parser.add_argument(
        "--allow-model-silver-shadow",
        action="store_true",
        default=os.environ.get("FS_MODEL_ALLOW_MODEL_SILVER_SHADOW", "").strip().lower() in ("1", "true", "yes"),
    )
    parser.add_argument("--backlog", type=int, default=DEFAULT_SOCKET_BACKLOG)
    return parser


def _parse_uid_list(raw: str | None) -> frozenset[int] | None:
    if raw is None or not raw.strip():
        return None
    uids = {int(tok.strip()) for tok in raw.split(",") if tok.strip()}
    worker.require(bool(uids) and all(0 <= u <= 0xFFFFFFFF for u in uids), "invalid_allowed_uids")
    return frozenset(uids)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_cli_parser().parse_args(argv)
    stop_event = threading.Event()

    def _on_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    policy = (
        ModelLoadPolicy(
            allow_synthetic_shadow=bool(args.allow_synthetic_shadow),
            allow_model_silver_shadow=bool(args.allow_model_silver_shadow),
            resolve_rollout_active=True,
            require_non_empty_catalog=True,
        )
        if args.registry_root
        else None
    )
    with serve(
        args.socket,
        group_shared=bool(args.group_shared),
        allowed_uids=_parse_uid_list(args.allowed_uids),
        request_deadline_s=args.deadline_s,
        registry_root=args.registry_root,
        model_load_policy=policy,
        backlog=args.backlog,
    ):
        while not stop_event.wait(timeout=0.5):
            pass
    return 0


__all__ = [
    "DEFAULT_MAX_OCR_PAGES",
    "DEFAULT_REQUEST_DEADLINE_S",
    "DEFAULT_SOCKET_BACKLOG",
    "FRAME",
    "HARD_MAX_OCR_PAGES",
    "LOCK",
    "RequestTotals",
    "allowed_peer_uids",
    "build_cli_parser",
    "handle",
    "main",
    "max_ocr_pages",
    "prepare_socket_path",
    "request_deadline_s_from_env",
    "serve",
    "unpack_peercred",
    "verify",
]

if __name__ == "__main__":
    raise SystemExit(main())
