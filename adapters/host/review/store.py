"""SnapshotArchiveReviewStore backing the neutral 6-endpoint Review/Inspection API."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import mimetypes
from pathlib import Path
from typing import Any

import jsonschema
from PIL import Image

from adapters.host.review.projector import snapshot_to_amendments
from ops.scratch import Scratch

_ROOT = Path(__file__).resolve().parents[3]
_REF_SCHEMA_PATH = _ROOT / "schemas/eval/v1/reference-snapshot.json"
_REF_VALIDATOR = jsonschema.Draft202012Validator(json.loads(_REF_SCHEMA_PATH.read_bytes()))
_MAX_GZ_BYTES = 128 * 1024 * 1024


def _safe_doc_id(doc_id: str) -> str:
    if not doc_id or "/" in doc_id or "\\" in doc_id or "\x00" in doc_id or ".." in doc_id:
        raise ValueError(f"unsafe_doc_id:{doc_id}")
    return doc_id


def _load_gz_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(f"missing_snapshot:{path.name}")
    with gzip.GzipFile(fileobj=io.BytesIO(path.read_bytes())) as stream:
        raw = stream.read(_MAX_GZ_BYTES + 1)
    if len(raw) > _MAX_GZ_BYTES:
        raise ValueError("oversize_snapshot")
    return json.loads(raw.decode("utf-8"))


def _save_gz_json_atomic(path: Path, data: Mapping[str, Any]) -> None:
    payload = json.dumps(dict(data), ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    compressed = gzip.compress(payload, compresslevel=9, mtime=0)
    tmp_path = path.with_suffix(".gz.tmp")
    tmp_path.write_bytes(compressed)
    tmp_path.replace(path)


def _rewrite_sha256sums(root: Path) -> None:
    entries: list[str] = []
    for p in sorted(root.rglob("*.snapshot.json.gz"), key=lambda x: x.relative_to(root).as_posix()):
        if p.is_symlink():
            raise ValueError(f"symlink_forbidden:{p}")
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        entries.append(f"{digest}  {p.relative_to(root).as_posix()}")
    manifest = root / "SHA256SUMS"
    manifest.write_text("\n".join(entries) + ("\n" if entries else ""), encoding="utf-8")


class SnapshotArchiveReviewStore:
    """File-backed review store over corpus/snapshots/ + unpacked originals (updates SHA256SUMS)."""

    def __init__(
        self,
        snapshots_dir: Path,
        unpacked_dir: Path,
        *,
        index_path: Path | None = None,
    ) -> None:
        self.snapshots_dir = Path(snapshots_dir).resolve()
        self.unpacked_dir = Path(unpacked_dir).resolve()
        self.index_path = Path(index_path).resolve() if index_path else None
        self._meta_by_id: dict[str, dict[str, Any]] = {}
        if self.index_path and self.index_path.is_file():
            idx = json.loads(self.index_path.read_text(encoding="utf-8"))
            for row in idx.get("rows") or ():
                self._meta_by_id[str(row["code"])] = dict(row)

    def _find_snapshot_path(self, doc_id: str) -> tuple[Path, str]:
        safe = _safe_doc_id(doc_id)
        for p in sorted(self.snapshots_dir.rglob(f"{safe}.snapshot.json.gz")):
            if p.is_symlink() or not p.resolve().is_relative_to(self.snapshots_dir):
                continue
            rel = p.relative_to(self.snapshots_dir)
            group = rel.parts[0] if len(rel.parts) > 1 else ""
            return p, group
        raise FileNotFoundError(f"document_not_found:{safe}")

    def _find_original_path(self, doc_id: str, group: str) -> Path:
        meta = self._meta_by_id.get(doc_id)
        if meta:
            cand = self.unpacked_dir / group / f"{doc_id}.{meta['format']}"
            if cand.is_file() and not cand.is_symlink() and cand.resolve().is_relative_to(self.unpacked_dir):
                return cand
        search_dir = self.unpacked_dir / group if group else self.unpacked_dir
        if search_dir.is_dir():
            for p in sorted(search_dir.glob(f"{_safe_doc_id(doc_id)}.*")):
                if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(self.unpacked_dir):
                    return p
        raise FileNotFoundError(f"original_not_found:{doc_id}")

    def list_documents(self, *, status: str | None = None, fmt: str | None = None) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        approved = 0
        for p in sorted(self.snapshots_dir.rglob("*.snapshot.json.gz"), key=lambda x: x.name):
            if p.is_symlink():
                continue
            snap = _load_gz_json(p)
            doc_id = str(snap["snapshot_id"])
            rel = p.relative_to(self.snapshots_dir)
            group = rel.parts[0] if len(rel.parts) > 1 else ""
            meta = self._meta_by_id.get(doc_id) or {}
            doc_fmt = str(meta.get("format") or (snap.get("provenance") or {}).get("model") or "")
            prov = snap.get("provenance") or {}
            st = str(snap.get("status") or "silver")
            human_ok = st == "gold_verified" and prov.get("human_verified") is True
            if human_ok:
                approved += 1
            if status and st != status:
                continue
            if fmt and doc_fmt.lower() != fmt.lower():
                continue
            pages = snap.get("pages") or []
            n_blocks = sum(len(pg.get("blocks") or ()) for pg in pages)
            n_gaps = sum(1 for pg in pages for b in (pg.get("blocks") or ()) if b.get("value_state") == "gap")
            items.append(
                {
                    "doc_id": doc_id,
                    "group": group,
                    "format": doc_fmt,
                    "family_id": str(snap["family_id"]),
                    "status": st,
                    "human_verified": bool(prov.get("human_verified", False)),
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

    def get_document(self, doc_id: str) -> dict[str, Any]:
        snap_path, group = self._find_snapshot_path(doc_id)
        snap = _load_gz_json(snap_path)
        meta = self._meta_by_id.get(doc_id) or {}
        doc_fmt = str(meta.get("format") or (snap.get("provenance") or {}).get("model") or "")
        has_original = False
        try:
            self._find_original_path(doc_id, group)
            has_original = True
        except FileNotFoundError:
            pass
        return {
            "schema": "review-document/1",
            "doc_id": doc_id,
            "group": group,
            "format": doc_fmt,
            "has_original": has_original,
            "is_visual": doc_fmt.lower() in ("pdf", "jpg", "jpeg", "png"),
            "snapshot": snap,
        }

    def read_original(self, doc_id: str) -> tuple[bytes, str, str]:
        _, group = self._find_snapshot_path(doc_id)
        orig = self._find_original_path(doc_id, group)
        ctype = mimetypes.guess_type(orig.name)[0] or "application/octet-stream"
        return orig.read_bytes(), orig.name, ctype

    def render_page_png(self, doc_id: str, page_no: int, *, dpi: int = 150) -> bytes:
        _, group = self._find_snapshot_path(doc_id)
        orig = self._find_original_path(doc_id, group)
        eff_dpi = max(72, min(300, int(dpi)))
        ext = orig.suffix.lower()
        if ext in (".jpg", ".jpeg", ".png"):
            with Image.open(orig) as im:
                buf = io.BytesIO()
                im.convert("RGB").save(buf, format="PNG")
                return buf.getvalue()
        if ext == ".pdf":
            from adapters.ocr.engines import worker

            with Scratch():
                im = worker.rasterize(orig, max(1, int(page_no)), eff_dpi).convert("RGB")
                buf = io.BytesIO()
                im.save(buf, format="PNG")
                return buf.getvalue()
        raise ValueError(f"render_unsupported_for_format:{ext}")

    def apply_amendments(self, doc_id: str, edits: Sequence[Mapping[str, Any]], *, reviewer: str) -> dict[str, Any]:
        rev = (reviewer or "").strip()
        if not rev:
            raise ValueError("reviewer_required")
        snap_path, _ = self._find_snapshot_path(doc_id)
        before = _load_gz_json(snap_path)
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
                cell = next((c for c in tbl.get("cells") or () if int(c["row"]) == rr and int(c["col"]) == cc), None)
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
            prov["last_amended_by"] = rev
            prov["last_amended_at"] = datetime.now(timezone.utc).isoformat()
            after["provenance"] = prov
            _save_gz_json_atomic(snap_path, after)
            _rewrite_sha256sums(self.snapshots_dir)
        return {"schema": "review-amendment/1", "doc_id": doc_id, "count": len(amendments), "amendments": amendments}

    def set_status(
        self,
        doc_id: str,
        status: str,
        *,
        reviewer: str,
        notes: str = "",
        allow_with_discrepancies: bool = False,
    ) -> dict[str, Any]:
        if status not in ("silver", "gold_verified", "disputed"):
            raise ValueError(f"invalid_status:{status}")
        rev = (reviewer or "").strip()
        if not rev:
            raise ValueError("reviewer_required")
        snap_path, _ = self._find_snapshot_path(doc_id)
        snap = _load_gz_json(snap_path)
        prov = dict(snap.get("provenance") or {})
        discs = list(prov.get("discrepancies") or ())
        if status == "gold_verified":
            if discs and not (allow_with_discrepancies and notes.strip()):
                raise ValueError(f"cannot_approve_with_discrepancies:{len(discs)}")
            prov["human_verified"] = True
            prov["reviewer"] = rev
            prov["reviewed_at"] = datetime.now(timezone.utc).isoformat()
        else:
            prov["human_verified"] = False
            prov["reviewer"] = rev
            prov["reviewed_at"] = datetime.now(timezone.utc).isoformat()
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
            "doc_id": doc_id,
            "status": status,
            "human_verified": bool(prov.get("human_verified", False)),
            "reviewer": rev,
            "reviewed_at": prov.get("reviewed_at"),
        }
