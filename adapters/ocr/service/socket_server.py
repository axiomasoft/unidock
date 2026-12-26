"""Unix-socket OCR worker server and method.lock verifier."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import struct
import threading
import time

from adapters.ocr.layout.page import ROOT, worker
from adapters.ocr.service.local_table import MAX_RESPONSE_BYTES
from adapters.ocr.service.page_pipeline import observe_page
from ops.scratch import Scratch

LOCK = Path(__file__).resolve().parents[3] / "engines/ocr/method.lock"
FRAME = 1 << 20
DEFAULT_MAX_OCR_PAGES = 32
HARD_MAX_OCR_PAGES = 100_000


def max_ocr_pages() -> int:
    raw = os.environ.get("FS_OCR_MAX_PAGES")
    if raw is None:
        return DEFAULT_MAX_OCR_PAGES
    value = int(raw)
    worker.require(1 <= value <= HARD_MAX_OCR_PAGES, "max_pages")
    return value


def verify() -> str:
    for root, lock in ((ROOT, LOCK), (worker.WORK, worker.ENGINE / "control.lock")):
        for line in lock.read_text().splitlines():
            digest, name = line.split()
            worker.require(worker.sha((root / name).read_bytes()) == digest, "profile mismatch")
    worker.require(worker.ACTIVE.name == "best", "unregistered model")
    worker.ACTIVE.check()
    return worker.sha(LOCK.read_bytes())


def handle(sock, method, stats) -> None:
    sock.settimeout(4)
    sock.sendall(bytes.fromhex(method))
    with sock.makefile("rb") as stream:
        size, = struct.unpack(">I", stream.read(4))
        worker.require(0 < size <= 32768, "request")
        request = json.loads(stream.read(size), object_pairs_hook=worker.unique)
        worker.require(
            request["method"] == method
            and request["v"] == 1
            and 0 < request["bytes"] <= worker.PDF_INPUT_LIMIT
            and 1 <= request["page"] <= max_ocr_pages(),
            "method",
        )
        start = time.monotonic()
        worker.STATS.clear()
        with Scratch() as tmp:
            path = Path(tmp) / "source.pdf"
            worker.stream_pdf_to_path(stream, request["bytes"], path, request["sha"])
            rows = list(observe_page(path, request).records)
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
                engine_cpu_s=sum(w.get("cpu_s", 0) for w in worker.STATS),
                peak_kib=max((w["rss_kib"] for w in worker.STATS), default=0),
            )
        )


@contextmanager
def serve(path):
    method = verify()
    stop = threading.Event()
    stats: list[dict] = []
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        os.chmod(path, 0o666)
        server.listen(1)
        server.settimeout(0.2)

        def loop():
            while not stop.is_set():
                try:
                    sock, _ = server.accept()
                except TimeoutError:
                    continue
                with sock:
                    try:
                        _, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                        worker.require(uid == 33, "peer")
                        handle(sock, method, stats)
                    except Exception as error:
                        stats.append(dict(error=type(error).__name__))

        thread = threading.Thread(target=loop)
        thread.start()
        try:
            yield stats
        finally:
            stop.set()
            thread.join()


__all__ = ["DEFAULT_MAX_OCR_PAGES", "FRAME", "HARD_MAX_OCR_PAGES", "LOCK", "handle", "max_ocr_pages", "serve", "verify"]
