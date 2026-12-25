"""Isolated Poppler and Tesseract runner for local OCR without legacy Darkline dependencies."""

import hashlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import time

from PIL import Image

from adapters.ocr.engines.tess_profile import ACTIVE, ROOT, TESS, WORK
from adapters.wire import encode, require, sha, unique

ENGINE = ROOT / "engines/tesseract"
BINARY = sha((ENGINE / "control.lock").read_bytes())
PDF_INPUT_LIMIT = 512 << 20
PIXEL_LIMIT = 64 << 20
LIMIT = PDF_INPUT_LIMIT
STATS = []


def stream_pdf_to_path(stream, byte_count, dest_path, expected_sha, chunk_size=1 << 20):
    """Stream an incoming PDF into dest_path in bounded chunks while checking SHA-256."""
    require(0 < byte_count <= PDF_INPUT_LIMIT, "input_limit")
    require(chunk_size > 0, "chunk_size")
    hasher = hashlib.sha256()
    remaining = byte_count
    header_checked = False
    with Path(dest_path).open("wb") as out:
        while remaining > 0:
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


def run(op, cmd, path=None, data=b"", *, tess_lang=None, bundle=None):
    # No /home, PG sockets, host environment, writable mounts or network.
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
        "/tmp",
    ]
    if path is not None:
        require(Path(path).stat().st_size <= PDF_INPUT_LIMIT, "input_limit")
        args.extend(["--ro-bind", str(path), "/input.pdf"])
    if cmd[0] == "/tesseract" and bundle is not None:
        args.extend([
            "--ro-bind", str(bundle), "/bundle",
            "--setenv", "LD_LIBRARY_PATH", "/bundle",
            "--setenv", "TESSDATA_PREFIX", "/bundle/lang",
        ])
        cmd = ["/bundle/tesseract", *cmd[1:]]
    elif cmd[0] == "/tesseract":
        args.extend([
            "--ro-bind", str(TESS / "bin/tesseract"), "/tesseract",
            *ACTIVE.mounts(tess_lang),
            "--ro-bind", str(TESS / "lib/x86_64-linux-gnu"), "/libtess",
            "--setenv", "LD_LIBRARY_PATH", "/libtess",
            "--setenv", "TESSDATA_PREFIX", "/lang",
        ])
    else:
        args.extend([
            "--ro-bind", cmd[0], cmd[0],
            "--ro-bind", "/etc/fonts", "/etc/fonts",
            "--ro-bind", "/usr/share/fonts", "/usr/share/fonts",
            "--ro-bind", "/usr/share/poppler", "/usr/share/poppler",
            "--ro-bind", "/var/cache/fontconfig", "/var/cache/fontconfig",
        ])
    start = time.monotonic_ns()
    scratch_parent = os.environ.get("TMPDIR", str(WORK))
    with (
        tempfile.TemporaryFile(dir=scratch_parent) as dest,
        tempfile.TemporaryFile(dir=scratch_parent) as log,
    ):
        proc = subprocess.run(
            [
                "taskset",
                "-c",
                ",".join(map(str, sorted(os.sched_getaffinity(0))[:3])),
                "prlimit",
                "--as=1610612736" if bundle is None else "--as=268435456",
                "--cpu=30",
                "--fsize=100663296" if bundle is None else "--fsize=1048576",
                "--core=0",
                "--",
                *args,
                "--ro-bind",
                "/usr/bin/time",
                "/time",
                "--",
                "/time",
                "-f",
                "rss=%M",
                *cmd,
            ],
            input=data,
            stdout=dest,
            stderr=log,
            timeout=35,
            check=False,
        )
        log.seek(max(0, log.tell() - 2048))
        err = log.read().decode(errors="replace")
        rss = int(err.split("rss=")[-1].strip()) if "rss=" in err else 0
        STATS.append({
            "op": op,
            "us": (time.monotonic_ns() - start) // 1000,
            "rss_kib": rss,
            "exit": proc.returncode,
        })
        if proc.returncode:
            raise RuntimeError(f"{op}: {err[-280:]}")
        dest.seek(0)
        return dest.read()


def inventory(path):
    with Path(path).open("rb") as f:
        require(f.read(5) == b"%PDF-", "shifted_header")
    raw = run("pdfinfo", ["/usr/bin/pdfinfo", "/input.pdf"], path)
    pages = int(next(x for x in raw.splitlines() if x.startswith(b"Pages:")).split()[1])
    return {
        "pages": pages,
        "poppler": pages,
        "declared": pages,
        "objects": [None] * pages,
        "files": [],
        "gaps": [],
        "repairs": 0,
    }


def poppler(path, page, dpi):
    raw = run(
        "poppler",
        [
            "/usr/bin/pdftoppm",
            "-singlefile",
            "-cropbox",
            "-f",
            str(page),
            "-l",
            str(page),
            "-r",
            str(dpi),
            "/input.pdf",
        ],
        path,
    )
    im = Image.open(io.BytesIO(raw))
    require(im.width * im.height <= PIXEL_LIMIT, "pixel_limit")
    im.load()
    return im


def render(path, page, dpi):
    image = poppler(path, page, dpi).convert("RGBA")
    width_pt = image.width * 72 / dpi
    height_pt = image.height * 72 / dpi
    meta = {
        "page": page,
        "size": [image.width, image.height],
        "geometry": {
            "object": [page, 0],
            "rotate": 0,
            "media": [0, 0, width_pt, height_pt],
            "crop": [0, 0, width_pt, height_pt],
            "unit": 1,
        },
        "native": {"visible": "", "hidden": "", "glyphs": []},
        "raster": [],
        "operators": [],
    }
    return meta, image


def mixed(s):
    return any("а" <= c <= "я" or c == "ё" for c in s.lower()) and any(
        "a" <= c <= "z" for c in s.lower()
    )


def paddle(im, models=True, testing=False):
    raise RuntimeError("paddle_unavailable")


def tesseract(im, dpi, lang="rus", *, profile=ACTIVE, bundle=None, psm=None, paragraphs=False):
    require(bundle is not None or profile is ACTIVE, "profile requires pinned bundle")
    buf = io.BytesIO()
    im.convert("RGB").save(buf, format="PPM")
    raw = run(
        "tesseract",
        [
            "/tesseract",
            "stdin",
            "stdout",
            "-l",
            lang,
            "--dpi",
            str(dpi),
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
        rows.append({
            "text": fields[-1],
            "mixed": mixed(fields[-1]),
            "confidence": float(fields[10]),
            "block": int(fields[2]),
            "line": int(fields[4]),
            **({"paragraph": int(fields[3])} if paragraphs else {}),
            "quad": [
                [u, v] for u, v in [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
            ],
        })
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
    "WORK",
    "encode",
    "inventory",
    "mixed",
    "paddle",
    "poppler",
    "render",
    "require",
    "run",
    "sha",
    "stream_pdf_to_path",
    "tesseract",
    "unique",
]
