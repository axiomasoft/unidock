"""Hardened Unix-socket OCR worker server and method.lock verifier."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import struct
import threading
import time

from adapters.ocr.engines.registry import EngineRegistry, default_registry
from adapters.ocr.service.local_table import MAX_RESPONSE_BYTES
from adapters.ocr.service.page_pipeline import observe_page
from adapters.ocr.service.page_prep import ROOT, worker
from ops.scratch import Scratch

LOCK = Path(__file__).resolve().parents[3] / "engines/ocr/method.lock"
FRAME = 1 << 20
DEFAULT_MAX_OCR_PAGES = 32
HARD_MAX_OCR_PAGES = 100_000
DEFAULT_REQUEST_DEADLINE_S = 30.0
_PEERCRED_FMT = "iII"
_PEERCRED_SIZE = struct.calcsize(_PEERCRED_FMT)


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


def handle(
    sock,
    method,
    stats,
    *,
    request_deadline_s: float = DEFAULT_REQUEST_DEADLINE_S,
    registry: EngineRegistry | None = None,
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
            request["method"] == method
            and request["v"] == 1
            and 0 < request["bytes"] <= worker.PDF_INPUT_LIMIT
            and 1 <= request["page"] <= max_ocr_pages(),
            "method",
        )
        with worker.capture_stats() as req_stats:
            with Scratch() as tmp:
                path = Path(tmp) / "source.pdf"
                worker.stream_pdf_to_path(
                    stream,
                    request["bytes"],
                    path,
                    request["sha"],
                    deadline=deadline,
                )
                rows = list(observe_page(path, request, registry=registry).records)
        frame = worker.encode(dict(request=request, records=rows))
        worker.require(len(frame) <= MAX_RESPONSE_BYTES, "response")
        if request.get("chunked"):
            for offset in range(0, len(frame), FRAME):
                chunk = frame[offset : offset + FRAME]
                sock.sendall(struct.pack(">I", len(chunk)) + chunk)
            sock.sendall(struct.pack(">I", 0))
        else:
            sock.sendall(struct.pack(">I", len(frame)) + frame)
        stats.append(
            dict(
                page=request["page"],
                seconds=round(time.monotonic() - start, 3),
                bytes=len(frame),
                records=len(rows),
                engine_cpu_s=sum(w.get("cpu_s", 0) for w in req_stats),
                peak_kib=max((w["rss_kib"] for w in req_stats), default=0),
            )
        )


@contextmanager
def serve(
    path,
    *,
    group_shared: bool = False,
    allowed_uids: frozenset[int] | None = None,
    request_deadline_s: float = DEFAULT_REQUEST_DEADLINE_S,
    registry: EngineRegistry | None = None,
):
    method = verify()
    accepted_uids = allowed_peer_uids(allowed_uids)
    shared_registry = registry if registry is not None else default_registry(eslav_enabled=True)
    sock_path = Path(path)
    worker.require(not sock_path.is_symlink(), "socket_symlink_forbidden")
    stop = threading.Event()
    stats: list[dict] = []
    with socket.socket(socket.AF_UNIX) as server:
        mask = 0o117 if group_shared else 0o177
        old_umask = os.umask(mask)
        try:
            server.bind(str(sock_path))
        finally:
            os.umask(old_umask)
        os.chmod(sock_path, 0o660 if group_shared else 0o600)
        server.listen(1)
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
                            request_deadline_s=request_deadline_s,
                            registry=shared_registry,
                        )
                    except Exception as error:
                        stats.append(dict(error=type(error).__name__))

        thread = threading.Thread(target=loop)
        thread.start()
        try:
            yield stats
        finally:
            stop.set()
            thread.join()


__all__ = [
    "DEFAULT_MAX_OCR_PAGES",
    "DEFAULT_REQUEST_DEADLINE_S",
    "FRAME",
    "HARD_MAX_OCR_PAGES",
    "LOCK",
    "allowed_peer_uids",
    "handle",
    "max_ocr_pages",
    "serve",
    "unpack_peercred",
    "verify",
]
