"""Isolated pdf-render-worker and Tesseract runner for local OCR (zero GPL Poppler)."""

import contextvars
import hashlib
import io
import json
import math
import os
import shutil
import struct
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from PIL import Image

from adapters.ocr.engines.tess_profile import ACTIVE, ROOT, TESS, WORK
from adapters.wire import encode, require, sha, unique
from ops.scratch import Scratch

ENGINE = ROOT / "engines/tesseract"
BINARY = sha((ENGINE / "control.lock").read_bytes())
PDF_INPUT_LIMIT = 512 << 20
PIXEL_LIMIT = 64 << 20
TESSERACT_MAX_PIXELS = 12_000_000
LIMIT = PDF_INPUT_LIMIT
STATS: list[dict] = []
_MAX_GLOBAL_STATS = 1024
_REQUEST_STATS: contextvars.ContextVar[list[dict] | None] = contextvars.ContextVar("unidock_worker_stats", default=None)


@contextmanager
def capture_stats():
    """Scope worker invocation metrics to a single request instead of leaking globally."""
    bucket: list[dict] = []
    token = _REQUEST_STATS.set(bucket)
    try:
        yield bucket
    finally:
        _REQUEST_STATS.reset(token)


def _record_stat(entry: dict) -> None:
    bucket = _REQUEST_STATS.get()
    if bucket is not None:
        bucket.append(entry)
        return
    if len(STATS) >= _MAX_GLOBAL_STATS:
        del STATS[: _MAX_GLOBAL_STATS // 2]
    STATS.append(entry)


def stream_pdf_to_path(stream, byte_count, dest_path, expected_sha, chunk_size=1 << 20, *, deadline=None):
    """Stream an incoming PDF into dest_path in bounded chunks while checking SHA-256 and deadline."""
    require(0 < byte_count <= PDF_INPUT_LIMIT, "input_limit")
    require(chunk_size > 0, "chunk_size")
    hasher = hashlib.sha256()
    remaining = byte_count
    header_checked = False
    with Path(dest_path).open("wb") as out:
        while remaining > 0:
            if deadline is not None and time.monotonic() > deadline:
                raise TimeoutError("stream_deadline_exceeded")
            chunk = stream.read(min(chunk_size, remaining))
            require(bool(chunk), "truncated_source")
            if not header_checked:
                require(chunk.startswith(b"%PDF-"), "source")
                header_checked = True
            hasher.update(chunk)
            out.write(chunk)
            remaining -= len(chunk)
    require(hasher.hexdigest() == expected_sha, "source")
    return byte_count


def find_render_worker():
    """Locate the isolated pdf-render-worker binary."""
    candidates = []
    explicit = os.environ.get("UNIDOCK_PDF_RENDER_WORKER")
    if explicit:
        candidates.append(Path(explicit))
    target_dir = os.environ.get("CARGO_TARGET_DIR")
    if target_dir:
        base = Path(target_dir)
        candidates.extend([base / "release/pdf-render-worker", base / "debug/pdf-render-worker"])
    candidates.extend(
        [
            ROOT / "target/release/pdf-render-worker",
            ROOT / "target/debug/pdf-render-worker",
            Path("/pdf-render-worker"),
        ]
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    raise RuntimeError("pdf_render_worker_not_found")


def _read_exact(stream, size):
    buf = bytearray()
    while len(buf) < size:
        chunk = stream.read(size - len(buf))
        if not chunk:
            raise RuntimeError("pdf_render_worker_truncated_response")
        buf.extend(chunk)
    return bytes(buf)


def call_render_worker(payload, pdf_path=None):
    """Execute one-shot isolated pdf-render-worker over framed stdin/stdout."""
    binary = find_render_worker()
    pdf_bytes = b""
    if pdf_path is not None:
        size = Path(pdf_path).stat().st_size
        require(0 < size <= PDF_INPUT_LIMIT, "input_limit")
        pdf_bytes = Path(pdf_path).read_bytes()
    header = dict(payload)
    header["pdf_bytes"] = len(pdf_bytes)
    hdr_bytes = json.dumps(header, separators=(",", ":")).encode("utf-8")
    frame = struct.pack(">I", len(hdr_bytes)) + hdr_bytes + pdf_bytes

    prlimit_bin = shutil.which("prlimit")
    if not prlimit_bin:
        raise RuntimeError("prlimit_unavailable")
    cmd = [prlimit_bin, "--as=536870912", "--cpu=30", "--core=0", "--", str(binary)]
    start = time.monotonic_ns()
    proc = subprocess.run(  # noqa: S603 - sandboxed pdf-render-worker binary with list argv
        cmd, input=frame, capture_output=True, timeout=35, check=False
    )
    _record_stat(
        {
            "op": f"render_worker:{payload.get('op', 'unknown')}",
            "us": (time.monotonic_ns() - start) // 1000,
            "rss_kib": 0,
            "exit": proc.returncode,
        }
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace")[-280:]
        raise RuntimeError(f"pdf_render_worker:{proc.returncode}:{err}")
    stream = io.BytesIO(proc.stdout)
    (meta_len,) = struct.unpack(">I", _read_exact(stream, 4))
    meta = json.loads(_read_exact(stream, meta_len).decode("utf-8"))
    (png_len,) = struct.unpack(">I", _read_exact(stream, 4))
    png_bytes = _read_exact(stream, png_len) if png_len > 0 else b""
    if not meta.get("ok"):
        raise RuntimeError(f"pdf_render_worker_error:{meta.get('error', 'unknown')}")
    return meta, png_bytes


def _affinity_slice(width=3):
    avail = sorted(os.sched_getaffinity(0))
    if len(avail) <= width:
        return avail
    off = (os.getpid() * width) % len(avail)
    return [avail[(off + i) % len(avail)] for i in range(width)]


def _bwrap_command(cmd, path, tess_lang, bundle):
    args = [
        "bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--setenv",
        "RAYON_NUM_THREADS",
        "3",
        "--setenv",
        "RTEN_NUM_THREADS",
        "3",
        "--setenv",
        "OMP_THREAD_LIMIT",
        "1",
        "--setenv",
        "MALLOC_ARENA_MAX",
        "2",
        "--setenv",
        "LC_ALL",
        "C",
        "--ro-bind",
        "/usr/lib",
        "/usr/lib",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--ro-bind",
        "/usr/lib64",
        "/usr/lib64",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",  # noqa: S108 - isolated tmpfs inside bwrap mount namespace
    ]
    if path is not None:
        require(Path(path).stat().st_size <= PDF_INPUT_LIMIT, "input_limit")
        args.extend(["--ro-bind", str(path), "/input.pdf"])
    if bundle is not None:
        args.extend(
            [
                "--ro-bind",
                str(bundle),
                "/bundle",
                "--setenv",
                "LD_LIBRARY_PATH",
                "/bundle",
                "--setenv",
                "TESSDATA_PREFIX",
                "/bundle/lang",
            ]
        )
        cmd = ["/bundle/tesseract", *cmd[1:]]
    else:
        args.extend(
            [
                "--ro-bind",
                str(TESS / "bin/tesseract"),
                "/tesseract",
                *ACTIVE.mounts(tess_lang),
                "--ro-bind",
                str(TESS / "lib/x86_64-linux-gnu"),
                "/libtess",
                "--setenv",
                "LD_LIBRARY_PATH",
                "/libtess",
                "--setenv",
                "TESSDATA_PREFIX",
                "/lang",
            ]
        )
    return [*args, "--ro-bind", "/usr/bin/time", "/time", "--", "/time", "-f", "rss=%M", *cmd]


def run(op, cmd, path=None, data=b"", *, tess_lang=None, bundle=None):
    """Use exactly one configured sandbox, never retry without isolation."""
    require(cmd[0] == "/tesseract", "unsupported_bwrap_binary")
    sandbox = os.environ.get("FS_TESSERACT_SANDBOX", "bwrap")
    if sandbox == "landlock":
        from adapters.ocr.engines.tess_sandbox import isolated_command

        require(path is None and bundle is None and ACTIVE.name == "best", "unregistered model")
        args, env = isolated_command(cmd, tess_lang)
    else:
        require(sandbox == "bwrap", "unknown sandbox")
        args, env = _bwrap_command(cmd, path, tess_lang, bundle), None
    start = time.monotonic_ns()
    cores = _affinity_slice(3)
    with Scratch() as scratch_dir:
        dest_path = Path(scratch_dir) / "stdout.bin"
        log_path = Path(scratch_dir) / "stderr.log"
        taskset_bin = shutil.which("taskset")
        if not taskset_bin:
            raise RuntimeError("taskset_unavailable")
        with dest_path.open("w+b") as dest, log_path.open("w+b") as log:
            proc = subprocess.run(  # noqa: S603 - sandboxed OCR command with list argv
                [
                    taskset_bin,
                    "-c",
                    ",".join(map(str, cores)),
                    "prlimit",
                    "--as=1610612736" if bundle is None else "--as=268435456",
                    "--cpu=30",
                    "--fsize=100663296" if bundle is None else "--fsize=1048576",
                    "--core=0",
                    "--",
                    *args,
                ],
                env=env,
                input=data,
                stdout=dest,
                stderr=log,
                timeout=35,
                check=False,
            )
            log.seek(max(0, log.tell() - 2048))
            err = log.read().decode(errors="replace")
            rss = int(err.split("rss=")[-1].strip()) if "rss=" in err else 0
            _record_stat(
                {"op": op, "us": (time.monotonic_ns() - start) // 1000, "rss_kib": rss, "exit": proc.returncode}
            )
            if proc.returncode:
                raise RuntimeError(f"{op}: {err[-280:]}")
            dest.seek(0)
            return dest.read()


def inventory(path):
    with Path(path).open("rb") as f:
        require(f.read(5) == b"%PDF-", "shifted_header")
    meta, _ = call_render_worker({"op": "inventory"}, path)
    pages = int(meta["pages"])
    return {
        "pages": pages,
        "renderer": pages,
        "declared": pages,
        "backend": meta.get("backend"),
        "objects": [None] * pages,
        "files": [],
        "gaps": [],
        "repairs": 0,
    }


def render_page(path, page, dpi, *, tile=None, strip_annotations=False, extract_native=True, ink_check=True):
    payload = {
        "op": "render",
        "page": int(page),
        "dpi": int(dpi),
        "strip_annotations": bool(strip_annotations),
        "extract_native": bool(extract_native),
        "ink_check": bool(ink_check),
    }
    if tile is not None:
        payload["tile"] = [int(v) for v in tile]
    resp, png_bytes = call_render_worker(payload, path)
    im = Image.open(io.BytesIO(png_bytes))
    require(im.width * im.height <= PIXEL_LIMIT, "pixel_limit")
    im.load()
    geo = resp.get("geometry") or {}
    native = resp.get("native") or {"visible": "", "hidden": "", "glyphs": []}
    native.setdefault("glyphs", [])
    meta = {
        "page": page,
        "size": [im.width, im.height],
        "geometry": geo,
        "native": native,
        "ink_check": resp.get("ink_check"),
        "stripped_sig_annots": resp.get("stripped_sig_annots", 0),
        "render_backend": resp.get("backend"),
        "raster": [],
        "operators": [],
    }
    return meta, im


def rasterize(path, page, dpi, *, tile=None, strip_annotations=False):
    _, im = render_page(
        path, page, dpi, tile=tile, strip_annotations=strip_annotations, extract_native=False, ink_check=False
    )
    return im


def render(path, page, dpi, *, tile=None, strip_annotations=False):
    meta, im = render_page(path, page, dpi, tile=tile, strip_annotations=strip_annotations)
    return meta, im.convert("RGBA")


def mixed(s):
    return any("а" <= c <= "я" or c == "ё" for c in s.lower()) and any("a" <= c <= "z" for c in s.lower())


def paddle(im, models=True, testing=False, *, runner=None, weights_dir=None):
    """Run PP-OCRv6 FP32 runner with full CTC logits and conditional 2nd voice."""
    del models, testing
    from adapters.ocr.engines.paddle_runner import PaddleOcrV6Runner

    active = runner if runner is not None else PaddleOcrV6Runner(weights_dir=weights_dir)
    result = active.run(im)
    if result.status in ("RUNTIME_UNAVAILABLE", "WEIGHTS_UNAVAILABLE"):
        gap = result.gaps[0] if result.gaps else result.status.lower()
        raise RuntimeError(gap)
    return list(result.words), dict(
        status=result.status,
        backend=result.backend,
        model_id=result.model_id,
        second_voice_calls=result.second_voice_calls,
        gaps=list(result.gaps),
        diagnostics=dict(result.diagnostics),
    )


def _fit_tesseract_image(im: Image.Image, dpi: int) -> tuple[Image.Image, int, float]:
    """Bound Tesseract raster size to TESSERACT_MAX_PIXELS without altering <=12 MP scans."""
    rgb = im.convert("RGB")
    area = rgb.width * rgb.height
    if area <= TESSERACT_MAX_PIXELS:
        return rgb, int(dpi), 1.0
    scale = math.sqrt(TESSERACT_MAX_PIXELS / area)
    new_w = max(1, round(rgb.width * scale))
    new_h = max(1, round(rgb.height * scale))
    resized = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)
    eff_dpi = max(72, round(int(dpi) * scale))
    return resized, eff_dpi, scale


def tesseract(im, dpi, lang="rus", *, profile=ACTIVE, bundle=None, psm=None, paragraphs=False):
    require(bundle is not None or profile is ACTIVE, "profile requires pinned bundle")
    orig_w, orig_h = im.width, im.height
    work_im, eff_dpi, scale = _fit_tesseract_image(im, dpi)
    buf = io.BytesIO()
    work_im.save(buf, format="PPM")
    raw = run(
        "tesseract",
        [
            "/tesseract",
            "stdin",
            "stdout",
            "-l",
            lang,
            "--dpi",
            str(eff_dpi),
            "--psm",
            str(profile.psm if psm is None else psm),
            "tsv",
        ],
        data=buf.getvalue(),
        tess_lang=lang,
        bundle=bundle,
    )
    rows = []
    for line in raw.decode().splitlines():
        fields = line.split("\t", 11)
        if fields[0] != "5":
            continue
        x, y, w, h = map(int, fields[6:10])
        pts = [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
        if scale < 1.0:
            pts = [(min(orig_w, max(0, round(u / scale))), min(orig_h, max(0, round(v / scale)))) for u, v in pts]
        rows.append(
            {
                "text": fields[-1],
                "mixed": mixed(fields[-1]),
                "confidence": float(fields[10]),
                "block": int(fields[2]),
                "line": int(fields[4]),
                **({"paragraph": int(fields[3])} if paragraphs else {}),
                "quad": [[u, v] for u, v in pts],
            }
        )
    return rows


__all__ = [
    "ACTIVE",
    "BINARY",
    "ENGINE",
    "LIMIT",
    "PDF_INPUT_LIMIT",
    "PIXEL_LIMIT",
    "ROOT",
    "STATS",
    "TESS",
    "TESSERACT_MAX_PIXELS",
    "WORK",
    "_fit_tesseract_image",
    "call_render_worker",
    "capture_stats",
    "encode",
    "find_render_worker",
    "inventory",
    "mixed",
    "paddle",
    "rasterize",
    "render",
    "render_page",
    "require",
    "run",
    "sha",
    "stream_pdf_to_path",
    "tesseract",
    "unique",
]
