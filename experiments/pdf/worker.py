"""E05's isolated Linux trial profile. Only one immutable source or RGBA frame per call."""

import hashlib
import io
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from jsonschema import Draft202012Validator
from PIL import Image
from tess_profile import ACTIVE, TESS

ROOT = Path(__file__).resolve().parents[2]
WORK = ROOT / "target/e05"
BIN = WORK / "build/debug/fs-darkline"
ENGINE = ROOT / "engines/darkline"
FRAME = Draft202012Validator(json.loads((ENGINE / "frame.schema.json").read_text()))
STATS = []
LIMIT = 16 << 20


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(obj):
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def unique(items):
    result = dict(items)
    require(len(items) == len(result), "duplicate_key")
    return result


def unframe(raw):
    size = int.from_bytes(raw[:4], "big")
    require(0 < size <= 32 << 20 and len(raw) >= 4 + size, "metadata")
    meta = json.loads(raw[4 : 4 + size], object_pairs_hook=unique)
    require(FRAME.is_valid(meta), "schema")
    body = raw[4 + size :]
    require(
        meta["v"] == 1
        and len(body) == meta["bytes"] <= 64 << 20
        and sha(body) == meta["sha"],
        "truncated_frame",
    )
    return meta["result"], body


def run(op, cmd, path=None, data=b"", models=True, *, tess_lang=None, bundle=None):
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
    if path:
        require(path.stat().st_size <= LIMIT, "input_limit")
        args.extend(["--ro-bind", path, "/input.pdf"])
    if cmd[0] == "/worker":
        require(
            BIN.stat().st_ino == BINARY_INODE and sha(BIN.read_bytes()) == BINARY,
            "worker_changed",
        )
        args.extend(["--ro-bind", BIN, "/worker"])
        if op == "ocr.ru":
            args.extend(["--ro-bind", WORK / "models", "/models"])
            if models:
                args.extend(["--ro-bind", WORK / "extra", "/extra"])
    elif cmd[0] == "/tesseract" and bundle is not None:
        # Private, checked copies of the executable, two libraries, TSV and one language.
        args.extend(["--ro-bind", bundle, "/bundle",
                     "--setenv", "LD_LIBRARY_PATH", "/bundle",
                     "--setenv", "TESSDATA_PREFIX", "/bundle/lang"])
        cmd = ["/bundle/tesseract", *cmd[1:]]
    elif cmd[0] == "/tesseract":
        args.extend(
            [
                "--ro-bind",
                TESS / "bin/tesseract",
                "/tesseract",
                *ACTIVE.mounts(tess_lang),
                "--ro-bind",
                TESS / "lib/x86_64-linux-gnu",
                "/libtess",
                "--setenv",
                "LD_LIBRARY_PATH",
                "/libtess",
                "--setenv",
                "TESSDATA_PREFIX",
                "/lang",
            ]
        )
    else:
        args.extend(
            [
                "--ro-bind",
                cmd[0],
                cmd[0],
                "--ro-bind",
                "/etc/fonts",
                "/etc/fonts",
                "--ro-bind",
                "/usr/share/fonts",
                "/usr/share/fonts",
                "--ro-bind",
                "/usr/share/poppler",
                "/usr/share/poppler",
                "--ro-bind",
                "/var/cache/fontconfig",
                "/var/cache/fontconfig",
            ]
        )
    start = time.monotonic_ns()
    with (
        tempfile.TemporaryFile(dir=os.environ.get("TMPDIR", WORK)) as dest,
        tempfile.TemporaryFile(dir=os.environ.get("TMPDIR", WORK)) as log,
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
        STATS.append(
            {
                "op": op,
                "us": (time.monotonic_ns() - start) // 1000,
                "rss_kib": rss,
                "exit": proc.returncode,
            }
        )
        if proc.returncode:
            raise RuntimeError(f"{op}: {err[-280:]}")
        dest.seek(0)
        return dest.read()


def dl(path, op, *args, data=b"", models=True):
    return unframe(run(op, ["/worker", op, *map(str, args)], path, data, models))


def inventory(path):
    with path.open("rb") as f:
        require(f.read(5) == b"%PDF-", "shifted_header")
    info, _ = dl(path, "inspect")
    raw = run("pdfinfo", ["/usr/bin/pdfinfo", "/input.pdf"], path)
    info["poppler"] = int(
        next(x for x in raw.splitlines() if x.startswith(b"Pages:")).split()[1]
    )
    if (
        len({info["poppler"], info["declared"], len(info["objects"]), info["pages"]})
        != 1
    ):
        info["gaps"].append("incomplete_inventory")
    if info["repairs"]:
        info["gaps"].append("repair")
    return info


def render(path, page, dpi):
    meta, data = dl(path, "page", page, dpi)
    w, h = meta["size"]
    require(
        page == meta["page"] and 0 < w * h <= LIMIT and len(data) == w * h * 4,
        "render_failed",
    )
    return meta, Image.frombytes("RGBA", (w, h), data)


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
    require(im.width * im.height <= LIMIT, "pixel_limit")
    im.load()
    return im


def mixed(s):
    return any("а" <= c <= "я" or c == "ё" for c in s.lower()) and any(
        "a" <= c <= "z" for c in s.lower()
    )


def paddle(im, models=True, testing=False):
    require(RU_READY or testing, "ru.probe required")
    data = im.convert("RGBA").tobytes()
    meta, _ = dl(None, "ocr.ru", *im.size, data=data, models=models)
    require(
        meta["pixels"] == sha(data) and meta["layer"]["space"] == "image",
        "pixel_mismatch",
    )
    words = []
    for bi, block in enumerate(meta["layer"]["blocks"]):
        for li, line in enumerate(block["lines"]):
            for word in line["words"]:
                words.append(
                    dict(
                        word,
                        block=bi,
                        line=li,
                        direction=block["direction"],
                        mixed=mixed(word["text"]),
                    )
                )
    return words, meta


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
        rows.append(
            {
                "text": fields[-1],
                "mixed": mixed(fields[-1]),
                "confidence": float(fields[10]),
                "block": int(fields[2]),
                "line": int(fields[4]),
                **({"paragraph": int(fields[3])} if paragraphs else {}),
                "quad": [
                    [u, v] for u, v in [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
                ],
            }
        )
    return rows


BINARY_INODE = BIN.stat().st_ino
BINARY = sha(BIN.read_bytes())
RU_READY = False


def probe():
    global RU_READY
    RU_READY = False
    ACTIVE.check()
    nonce = os.urandom(16).hex()
    hello, _ = dl(None, "hello", nonce)
    require(
        hello
        == {
            "nonce": nonce,
            "isolated": True,
            "max_frame": 32 << 20,
            "operations": ["inspect", "page", "ocr.ru", "tables"],
        },
        "hello",
    )
    _m, im = render(WORK / "mixed.pdf", 1, 300)
    words, meta = paddle(im, testing=True)
    text = " ".join(x["text"] for x in words)
    require(
        all(t in text for t in ["Кирпич", "0,8", "1 234,56", "987,65"])
        and any(w["mixed"] for w in words)
        and mixed("АB")
        and not mixed("АВ"),
        "ru.probe",
    )
    from geometry import polygon

    for w in words:
        polygon(w["quad"], im.size)
    RU_READY = True
    return {
        "words": len(words),
        "mixed": sum(w["mixed"] for w in words),
        "cold_us": meta["cold_us"],
        "load_us": meta["load_us"],
        "rss_kib": STATS[-1]["rss_kib"],
        "engine": meta["layer"]["engine"],
    }
