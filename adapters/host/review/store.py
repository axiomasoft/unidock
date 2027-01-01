"""Thread-safe SnapshotArchiveReviewStore backing the neutral 6-endpoint Review/Inspection API."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import mimetypes
import os
import re
import tempfile
import threading
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jsonschema
from PIL import Image

from adapters.common.reference_review import ReviewScope, clear_review, effective_status, individual_gold
from adapters.host.review.hidden_rows import read_xlsx_hidden_rows
from adapters.host.review.office_overlays import (
    build_office_preview_overlays,
    build_visual_preview_overlays,
)
from adapters.host.review.office_render import is_office_renderable, render_office_page_png
from adapters.host.review.projector import snapshot_to_amendments
from adapters.host.review.revision import archive_writer, read_revision, require_revision
from ops.scratch import Scratch

_ROOT = Path(__file__).resolve().parents[3]
_REF_SCHEMA_PATH = _ROOT / "schemas/eval/v1/reference-snapshot.json"
_REF_VALIDATOR = jsonschema.Draft202012Validator(json.loads(_REF_SCHEMA_PATH.read_bytes()))
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _safe_doc_id(doc_id: str) -> str:
    if not isinstance(doc_id, str) or not _SAFE_ID_RE.fullmatch(doc_id) or ".." in doc_id or doc_id.startswith("."):
        raise ValueError("unsafe_doc_id")
    return doc_id


def sanitize_download_filename(name: str) -> str:
    """Validate/sanitize download filename strictly to ^[A-Za-z0-9._-]{1,128}$ (blocks CRLF/quote injection)."""
    if _SAFE_ID_RE.fullmatch(name) and ".." not in name and not name.startswith("."):
        return name
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", name).lstrip(".")[:128]
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    return cleaned or "original.bin"


def _clean_title_line(raw: str, *, limit: int = 96) -> str:
    for part in str(raw or "").splitlines():
        norm = " ".join(part.split()).strip()
        if len(norm) >= 4 and sum(1 for ch in norm if ch.isalpha()) >= 3:
            return norm if len(norm) <= limit else (norm[: limit - 1].rstrip() + "…")
    return ""


def _extract_doc_title(snap: Mapping[str, Any]) -> str:
    pages = snap.get("pages") or ()
    blocks = (pages[0].get("blocks") or ()) if pages else ()
    for role in ("title", "header", "paragraph"):
        for blk in blocks:
            if blk.get("role") == role:
                title = _clean_title_line(str(blk.get("text") or ""))
                if title:
                    return title
    for blk in blocks:
        tbl = blk.get("table")
        if not isinstance(tbl, Mapping):
            continue
        for cell in tbl.get("cells") or ():
            title = _clean_title_line(str(cell.get("text") or ""))
            if title:
                return title
    return str(snap.get("family_id") or "")


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o644) -> None:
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
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _save_gz_json_atomic(path: Path, data: Mapping[str, Any]) -> None:
    payload = json.dumps(dict(data), ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    compressed = gzip.compress(payload, compresslevel=9, mtime=0)
    _atomic_write_bytes(path, compressed)


def _rewrite_sha256sums(root: Path) -> None:
    entries: list[str] = []
    for p in sorted(root.rglob("*.snapshot.json.gz"), key=lambda x: x.relative_to(root).as_posix()):
        if p.is_symlink():
            raise ValueError("symlink_forbidden")
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        entries.append(f"{digest}  {p.relative_to(root).as_posix()}")
    text = "\n".join(entries) + ("\n" if entries else "")
    _atomic_write_bytes(root / "SHA256SUMS", text.encode("utf-8"))


class SnapshotArchiveReviewStore:
    """Thread-safe file-backed review store over corpus/snapshots/ + unpacked originals (updates SHA256SUMS)."""

    def __init__(
        self,
        snapshots_dir: Path,
        unpacked_dir: Path,
        *,
        index_path: Path | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.snapshots_dir = Path(snapshots_dir).resolve()
        self.unpacked_dir = Path(unpacked_dir).resolve()
        self.index_path = Path(index_path).resolve() if index_path else None
        self._meta_by_id: dict[str, dict[str, Any]] = {}
        if self.index_path and self.index_path.is_file() and not self.index_path.is_symlink():
            idx = json.loads(self.index_path.read_text(encoding="utf-8"))
            for row in idx.get("rows") or ():
                self._meta_by_id[str(row["code"])] = dict(row)

    def _find_snapshot_path(self, doc_id: str) -> tuple[Path, str]:
        safe = _safe_doc_id(doc_id)
        expected_name = f"{safe}.snapshot.json.gz"
        for p in sorted(self.snapshots_dir.rglob("*.snapshot.json.gz")):
            if p.name != expected_name or p.is_symlink():
                continue
            resolved = p.resolve()
            if not resolved.is_relative_to(self.snapshots_dir):
                continue
            rel = p.relative_to(self.snapshots_dir)
            group = rel.parts[0] if len(rel.parts) > 1 else ""
            return p, group
        raise FileNotFoundError(f"document_not_found:{safe}")

    def _find_original_path(self, doc_id: str, group: str) -> Path:
        safe = _safe_doc_id(doc_id)
        if group and (not _SAFE_ID_RE.fullmatch(group) or ".." in group):
            raise FileNotFoundError(f"original_not_found:{safe}")
        meta = self._meta_by_id.get(safe)
        if meta:
            fmt = str(meta.get("format") or "")
            if _SAFE_ID_RE.fullmatch(fmt) and ".." not in fmt:
                cand = (self.unpacked_dir / group / f"{safe}.{fmt}") if group else (self.unpacked_dir / f"{safe}.{fmt}")
                if cand.is_file() and not cand.is_symlink() and cand.resolve().is_relative_to(self.unpacked_dir):
                    return cand
        search_dir = self.unpacked_dir / group if group else self.unpacked_dir
        if (
            search_dir.is_dir()
            and not search_dir.is_symlink()
            and search_dir.resolve().is_relative_to(self.unpacked_dir)
        ):
            prefix = f"{safe}."
            for p in sorted(search_dir.iterdir()):
                if (
                    p.name.startswith(prefix)
                    and p.is_file()
                    and not p.is_symlink()
                    and p.resolve().is_relative_to(self.unpacked_dir)
                ):
                    return p
        raise FileNotFoundError(f"original_not_found:{safe}")

    def list_documents(self, *, status: str | None = None, fmt: str | None = None) -> dict[str, Any]:
        with self._lock:
            items: list[dict[str, Any]] = []
            approved = 0
            for p in sorted(self.snapshots_dir.rglob("*.snapshot.json.gz"), key=lambda x: x.name):
                if p.is_symlink() or not p.resolve().is_relative_to(self.snapshots_dir):
                    continue
                snap, _ = read_revision(p)
                doc_id = str(snap["snapshot_id"])
                rel = p.relative_to(self.snapshots_dir)
                group = rel.parts[0] if len(rel.parts) > 1 else ""
                meta = self._meta_by_id.get(doc_id) or {}
                doc_fmt = str(meta.get("format") or (snap.get("provenance") or {}).get("model") or "")
                prov = snap.get("provenance") or {}
                st = effective_status(snap)
                if st == "gold_verified":
                    approved += 1
                if status and st != status:
                    continue
                if fmt and doc_fmt.lower() != fmt.lower():
                    continue
                pages = snap.get("pages") or []
                n_blocks = sum(len(pg.get("blocks") or ()) for pg in pages)
                n_gaps = sum(1 for pg in pages for b in (pg.get("blocks") or ()) if b.get("value_state") == "gap")
                orig_path_str: str | None = None
                try:
                    orig_path_str = str(self._find_original_path(doc_id, group))
                except FileNotFoundError:
                    orig_path_str = None
                items.append(
                    {
                        "doc_id": doc_id,
                        "group": group,
                        "title": _extract_doc_title(snap),
                        "original_path": orig_path_str,
                        "format": doc_fmt,
                        "family_id": str(snap["family_id"]),
                        "status": st,
                        "human_verified": individual_gold(snap),
                        "reviewer": prov.get("reviewer"),
                        "reviewed_at": prov.get("reviewed_at"),
                        "generator": prov.get("generator"),
                        "model": prov.get("model"),
                        "pages": len(pages),
                        "blocks": n_blocks,
                        "gaps": n_gaps,
                        "discrepancies": len(prov.get("discrepancies") or ()),
                        "source_sha": str(snap["source_sha"]),
                    }
                )
            return {"schema": "review-list/1", "total": len(items), "approved": approved, "documents": items}

    def list_training_summaries(self) -> list[dict[str, Any]]:
        """Single-pass O(N) summary including cohort for ControlStore.get_training_status()."""
        with self._lock:
            out: list[dict[str, Any]] = []
            for p in sorted(self.snapshots_dir.rglob("*.snapshot.json.gz"), key=lambda x: x.name):
                if p.is_symlink() or not p.resolve().is_relative_to(self.snapshots_dir):
                    continue
                snap, _ = read_revision(p)
                prov = snap.get("provenance") or {}
                out.append(
                    {
                        "doc_id": str(snap["snapshot_id"]),
                        "family_id": str(snap.get("family_id") or ""),
                        "status": effective_status(snap),
                        "human_verified": individual_gold(snap),
                        "reviewer": prov.get("reviewer"),
                        "cohort": str(snap.get("cohort") or "validation"),
                    }
                )
            return out

    def get_document(self, doc_id: str) -> dict[str, Any]:
        with self._lock:
            safe = _safe_doc_id(doc_id)
            snap_path, group = self._find_snapshot_path(safe)
            snap, revision = read_revision(snap_path)
            snap["status"] = effective_status(snap)
            snap["provenance"]["human_verified"] = individual_gold(snap)
            meta = self._meta_by_id.get(safe) or {}
            doc_fmt = str(meta.get("format") or (snap.get("provenance") or {}).get("model") or "")
            orig_path_str: str | None = None
            try:
                orig_path_str = str(self._find_original_path(safe, group))
            except FileNotFoundError:
                orig_path_str = None
            return {
                "schema": "review-document/1",
                "revision": revision,
                "doc_id": safe,
                "group": group,
                "format": doc_fmt,
                "has_original": orig_path_str is not None,
                "original_path": orig_path_str,
                "is_visual": doc_fmt.lower() in ("pdf", "jpg", "jpeg", "png"),
                "snapshot": snap,
            }

    def get_hidden_rows(
        self,
        doc_id: str,
        *,
        part: str,
        row_start: int,
        row_end: int,
        offset: int = 0,
        limit: int = 500,
    ) -> dict[str, Any]:
        with self._lock:
            safe = _safe_doc_id(doc_id)
            _, group = self._find_snapshot_path(safe)
            orig = self._find_original_path(safe, group)
        if orig.suffix.lower() not in (".xlsx", ".xlsm"):
            raise ValueError(f"hidden_rows_unsupported_for_format:{orig.suffix.lower()}")
        res = read_xlsx_hidden_rows(orig, part=part, row_start=row_start, row_end=row_end, offset=offset, limit=limit)
        res["doc_id"] = safe
        return res

    def read_original(self, doc_id: str) -> tuple[bytes, str, str]:
        with self._lock:
            safe = _safe_doc_id(doc_id)
            _, group = self._find_snapshot_path(safe)
            orig = self._find_original_path(safe, group)
            fname = sanitize_download_filename(orig.name)
            ctype = mimetypes.guess_type(fname)[0] or "application/octet-stream"
            return orig.read_bytes(), fname, ctype

    def render_page_with_meta(self, doc_id: str, page_no: int, *, dpi: int = 150) -> tuple[bytes, int | None]:
        with self._lock:
            safe = _safe_doc_id(doc_id)
            _, group = self._find_snapshot_path(safe)
            orig = self._find_original_path(safe, group)
        eff_dpi = max(72, min(300, int(dpi)))
        ext = orig.suffix.lower()
        if ext in (".jpg", ".jpeg", ".png"):
            with Image.open(orig) as im:
                buf = io.BytesIO()
                im.convert("RGB").save(buf, format="PNG")
                return buf.getvalue(), 1
        if ext == ".pdf":
            from adapters.ocr.engines import worker

            with Scratch():
                im = worker.rasterize(orig, max(1, int(page_no)), eff_dpi).convert("RGB")
                buf = io.BytesIO()
                im.save(buf, format="PNG")
                return buf.getvalue(), None
        if is_office_renderable(ext):
            return render_office_page_png(orig, page_no, dpi=eff_dpi)
        raise ValueError(f"render_unsupported_for_format:{ext}")

    def render_page_png(self, doc_id: str, page_no: int, *, dpi: int = 150) -> bytes:
        png, _ = self.render_page_with_meta(doc_id, page_no, dpi=dpi)
        return png

    def get_preview_overlays(self, doc_id: str) -> dict[str, Any]:
        with self._lock:
            safe = _safe_doc_id(doc_id)
            snap_path, group = self._find_snapshot_path(safe)
            snap, _ = read_revision(snap_path)
            meta = self._meta_by_id.get(safe) or {}
            doc_fmt = str(meta.get("format") or (snap.get("provenance") or {}).get("model") or "")
            if doc_fmt.lower() in ("pdf", "jpg", "jpeg", "png"):
                return build_visual_preview_overlays(safe, snap)
            try:
                orig = self._find_original_path(safe, group)
            except FileNotFoundError:
                return {"schema": "review-preview-overlays/1", "doc_id": safe, "total_pages": 0, "pages": []}
        if is_office_renderable(orig.suffix):
            try:
                return build_office_preview_overlays(safe, orig, snap)
            except Exception:
                return {"schema": "review-preview-overlays/1", "doc_id": safe, "total_pages": 0, "pages": []}
        return {"schema": "review-preview-overlays/1", "doc_id": safe, "total_pages": 0, "pages": []}

    def apply_amendments(
        self, doc_id: str, edits: Sequence[Mapping[str, Any]], *, reviewer: str, revision: str | None = None
    ) -> dict[str, Any]:
        rev = (reviewer or "").strip()
        if not rev:
            raise ValueError("reviewer_required")
        with self._lock, archive_writer(self.snapshots_dir):
            safe = _safe_doc_id(doc_id)
            snap_path, _ = self._find_snapshot_path(safe)
            before, current = read_revision(snap_path)
            require_revision(revision, current)
            after = json.loads(json.dumps(before, ensure_ascii=False))
            pages_by_no = {int(pg["page"]): pg for pg in after.get("pages") or ()}

            for edit in edits:
                pno = int(edit["page"])
                pg = pages_by_no.get(pno)
                if pg is None:
                    raise ValueError(f"page_not_found:{pno}")
                bid = str(edit["block_id"])
                blk = next((b for b in pg.get("blocks") or () if str(b.get("block_id")) == bid), None)
                if blk is None:
                    raise ValueError(f"block_not_found:{bid}")
                field = str(edit["field"])
                val = edit.get("value")
                if field in ("text", "role", "visibility", "value_state"):
                    if val is None and field == "value_state":
                        blk.pop("value_state", None)
                    else:
                        blk[field] = "" if val is None else str(val)
                elif field in ("cell_text", "cell_state"):
                    rr, cc = int(edit["row"]), int(edit["col"])
                    tbl = blk.get("table") or {}
                    cell = next(
                        (c for c in tbl.get("cells") or () if int(c["row"]) == rr and int(c["col"]) == cc), None
                    )
                    if cell is None:
                        raise ValueError(f"cell_not_found:{bid}:{rr}:{cc}")
                    if field == "cell_text":
                        cell["text"] = "" if val is None else str(val)
                    elif val is None:
                        cell.pop("value_state", None)
                    else:
                        cell["value_state"] = str(val)
                else:
                    raise ValueError(f"unsupported_edit_field:{field}")

            errs = list(_REF_VALIDATOR.iter_errors(after))
            if errs:
                raise ValueError(f"reference_snapshot_invalid:{errs[0].message}")
            amendments = snapshot_to_amendments(before, after, reviewer=rev)
            if amendments:
                prov = dict(after.get("provenance") or {})
                clear_review(prov)
                if after["status"] == "gold_verified":
                    after["status"] = "silver"
                prov["last_amended_by"] = rev
                prov["last_amended_at"] = datetime.now(UTC).isoformat()
                after["provenance"] = prov
                _save_gz_json_atomic(snap_path, after)
                _rewrite_sha256sums(self.snapshots_dir)
            return {"schema": "review-amendment/1", "doc_id": safe, "count": len(amendments), "amendments": amendments}

    def set_status(
        self,
        doc_id: str,
        status: str,
        *,
        reviewer: str,
        notes: str = "",
        review_scope: str = ReviewScope.UNSPECIFIED,
        allow_with_discrepancies: bool = False,
        revision: str | None = None,
    ) -> dict[str, Any]:
        if status not in ("silver", "gold_verified", "disputed"):
            raise ValueError(f"invalid_status:{status}")
        rev = (reviewer or "").strip()
        if not rev:
            raise ValueError("reviewer_required")
        with self._lock, archive_writer(self.snapshots_dir):
            safe = _safe_doc_id(doc_id)
            snap_path, _ = self._find_snapshot_path(safe)
            snap, current = read_revision(snap_path)
            prov = dict(snap.get("provenance") or {})
            discs = list(prov.get("discrepancies") or ())
            clear_review(prov)
            if status == "gold_verified":
                if review_scope != ReviewScope.INDIVIDUAL:
                    raise ValueError("individual_review_required")
                require_revision(revision, current)
                if discs and not allow_with_discrepancies:
                    raise ValueError(f"cannot_approve_with_discrepancies:{len(discs)}")
                prov["review_scope"] = ReviewScope.INDIVIDUAL.value
                prov["human_verified"] = True
            elif revision is not None:
                require_revision(revision, current)
            prov["reviewer"] = rev
            prov["reviewed_at"] = datetime.now(UTC).isoformat()
            if notes.strip():
                prov["review_notes"] = notes.strip()
            snap["status"] = status
            snap["provenance"] = prov
            errs = list(_REF_VALIDATOR.iter_errors(snap))
            if errs:
                raise ValueError(f"reference_snapshot_invalid:{errs[0].message}")
            _save_gz_json_atomic(snap_path, snap)
            _rewrite_sha256sums(self.snapshots_dir)
            return {
                "schema": "review-status/1",
                "doc_id": safe,
                "status": status,
                "human_verified": bool(prov.get("human_verified", False)),
                "reviewer": rev,
                "reviewed_at": prov.get("reviewed_at"),
            }
