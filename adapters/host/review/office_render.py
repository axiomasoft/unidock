"""Headless LibreOffice PDF conversion and cached PNG rendering for Office originals."""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from ops.scratch import Scratch

OFFICE_RENDER_EXTS = frozenset({".xlsx", ".xlsm", ".xlsb", ".xls", ".ods", ".docx", ".doc", ".rtf"})
_ROOT = Path(__file__).resolve().parents[3]
_SCRATCH_BASE = (_ROOT / "tmp").resolve()
_FALLBACK_CACHE_DIR = _ROOT / "target/office-preview-cache"
_SOFFICE_TIMEOUT_S = 50
_LOCKS_GUARD = threading.Lock()
_SHA_LOCKS: dict[str, threading.Lock] = {}


def _default_cache_dir() -> Path:
    tmpdir = os.environ.get("TMPDIR")
    if tmpdir:
        cand = Path(tmpdir).resolve()
        if cand.is_relative_to(_SCRATCH_BASE) and cand.is_dir():
            return cand / "office-preview-cache"
    return _FALLBACK_CACHE_DIR


def is_office_renderable(ext: str) -> bool:
    """Return True if the file extension can be converted to PDF via LibreOffice."""
    norm = ext.strip().lower()
    if norm and not norm.startswith("."):
        norm = f".{norm}"
    return norm in OFFICE_RENDER_EXTS


def _lock_for_sha(sha: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _SHA_LOCKS.get(sha)
        if lock is None:
            lock = threading.Lock()
            _SHA_LOCKS[sha] = lock
        return lock


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _convert_to_pdf(orig: Path, dest_pdf: Path) -> None:
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise RuntimeError("libreoffice_unavailable")
    with Scratch() as work:
        work_dir = Path(work)
        src_copy = work_dir / f"input{orig.suffix.lower()}"
        src_copy.write_bytes(orig.read_bytes())
        profile_dir = work_dir / "lo-profile"
        out_dir = work_dir / "out"
        profile_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            soffice,
            "--headless",
            "--nologo",
            "--nodefault",
            "--norestore",
            "--nolockcheck",
            f"-env:UserInstallation={profile_dir.resolve().as_uri()}",
            "--convert-to",
            "pdf",
            "--outdir",
            str(out_dir),
            str(src_copy),
        ]
        proc = subprocess.run(  # noqa: S603 - local soffice binary with list argv and isolated scratch profile
            cmd,
            capture_output=True,
            timeout=_SOFFICE_TIMEOUT_S,
            check=False,
        )
        out_pdf = out_dir / "input.pdf"
        if proc.returncode != 0 or not out_pdf.is_file():
            raise RuntimeError("libreoffice_convert_failed")
        pdf_bytes = out_pdf.read_bytes()
        if not pdf_bytes.startswith(b"%PDF-"):
            raise RuntimeError("libreoffice_convert_failed")
        _atomic_write_bytes(dest_pdf, pdf_bytes)


def _read_cached_pages(pages_path: Path) -> int | None:
    if not pages_path.is_file():
        return None
    try:
        val = int(pages_path.read_text(encoding="utf-8").strip())
        return val if val >= 1 else None
    except (OSError, ValueError):
        return None


def _ensure_cached_pdf(orig: Path, *, cache_dir: Path | None = None) -> tuple[Path, int]:
    from adapters.ocr.engines import worker

    sha = hashlib.sha256(orig.read_bytes()).hexdigest()
    cdir = Path(cache_dir) if cache_dir is not None else _default_cache_dir()
    with _lock_for_sha(sha):
        pdf_path = cdir / f"{sha}.pdf"
        pages_path = cdir / f"{sha}.pages.txt"
        if not pdf_path.is_file():
            _convert_to_pdf(orig, pdf_path)
        total_pages = _read_cached_pages(pages_path)
        if total_pages is None:
            inv = worker.inventory(pdf_path)
            total_pages = max(1, int(inv["pages"]))
            _atomic_write_bytes(pages_path, f"{total_pages}\n".encode("utf-8"))
        return pdf_path, total_pages


def render_office_page_png(
    orig: Path,
    page_no: int,
    *,
    dpi: int = 150,
    cache_dir: Path | None = None,
) -> tuple[bytes, int]:
    """Convert an Office original via LibreOffice (cached by SHA-256) and render one page as PNG."""
    from adapters.ocr.engines import worker

    eff_dpi = max(72, min(300, int(dpi)))
    pdf_path, total_pages = _ensure_cached_pdf(orig, cache_dir=cache_dir)
    eff_page = max(1, min(int(page_no), total_pages))
    with Scratch():
        im = worker.rasterize(pdf_path, eff_page, eff_dpi).convert("RGB")
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue(), total_pages
