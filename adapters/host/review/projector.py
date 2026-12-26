"""PostgreSQL 19 (lib_part/lib_block/lib_ir_*/rev_*) <-> reference-snapshot/1 projector."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

_VALID_ROLES = frozenset({
    "header", "title", "paragraph", "table", "cell", "footnote",
    "stamp", "signature", "sidebar", "drawing_callout", "unreadable",
})
_VALID_VIS = frozenset({"visible", "hidden", "ocg_off", "annotation"})
_VALID_CRIT = frozenset({"critical", "normal", "context"})
_VALID_STATE = frozenset({"present", "zero", "empty", "absent", "gap"})


def _normalize_bbox(raw: Any, w_mpt: float, h_mpt: float) -> list[float]:
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        x0, y0, x1, y1 = (float(v) for v in raw)
        if x1 >= x0 and y1 >= y0:
            return [x0, y0, x1, y1]
    return [0.0, 0.0, max(1.0, w_mpt), max(1.0, h_mpt)]


def db_rows_to_snapshot(
    meta: Mapping[str, Any],
    parts: Sequence[Mapping[str, Any]],
    blocks: Sequence[Mapping[str, Any]],
    *,
    overlays: Sequence[Mapping[str, Any]] = (),
    findings: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Project PostgreSQL 19 document rows into canonical reference-snapshot/1."""
    by_part: dict[str, list[Mapping[str, Any]]] = {}
    for blk in blocks:
        pid = str(blk.get("part") or blk.get("part_id") or "")
        by_part.setdefault(pid, []).append(blk)

    gap_by_part: dict[str, list[str]] = {}
    for fn in findings:
        if fn.get("state") == "gap" or fn.get("kind") == "gap":
            pid = str(fn.get("part") or fn.get("part_id") or "")
            gap_by_part.setdefault(pid, []).append(str(fn.get("reason") or fn.get("detail") or "gap"))

    overlay_by_block: dict[str, dict[str, Any]] = {
        str(ov["block_id"]): dict(ov)
        for ov in overlays
        if ov.get("block_id")
    }

    pages: list[dict[str, Any]] = []
    for pno, part in enumerate(parts, 1):
        pid = str(part.get("part") or part.get("part_id") or f"part{pno}")
        w_mpt = float(part.get("width_mpt") or 595000.0)
        h_mpt = float(part.get("height_mpt") or 842000.0)
        rot = int(part.get("rotation") or 0) % 360
        if rot not in (0, 90, 180, 270):
            rot = 0

        page_blocks: list[dict[str, Any]] = []
        for idx, raw_b in enumerate(by_part.get(pid, ()), 1):
            bid = str(raw_b.get("block_id") or f"{pid}:b{idx}")
            ov = overlay_by_block.get(bid, {})
            role = str(ov.get("role") or raw_b.get("role") or "paragraph")
            if role not in _VALID_ROLES:
                role = "paragraph"
            vis = str(ov.get("visibility") or raw_b.get("visibility") or "visible")
            if vis not in _VALID_VIS:
                vis = "visible"
            crit = str(ov.get("criticality") or raw_b.get("criticality") or "normal")
            if crit not in _VALID_CRIT:
                crit = "normal"
            bb = _normalize_bbox(raw_b.get("bbox") or raw_b.get("pdf_mpt"), w_mpt, h_mpt)
            item: dict[str, Any] = {
                "block_id": bid,
                "role": role,
                "bbox": bb,
                "pdf_mpt": bb,
                "text": str(ov.get("text") if "text" in ov else (raw_b.get("text") or "")),
                "visibility": vis,
                "criticality": crit,
                "address_ref": str(raw_b.get("address_ref") or f"{pid}:block:{idx}"),
            }
            vstate = ov.get("value_state") or raw_b.get("value_state")
            if vstate in _VALID_STATE:
                item["value_state"] = str(vstate)
            if isinstance(raw_b.get("table"), Mapping):
                item["table"] = dict(raw_b["table"])
            page_blocks.append(item)

        for g_idx, reason in enumerate(gap_by_part.get(pid, ()), 1):
            page_blocks.append(
                {
                    "block_id": f"{pid}:gap{g_idx}",
                    "role": "unreadable",
                    "bbox": [0.0, 0.0, 100000.0, 20000.0],
                    "text": f"gap:{reason}",
                    "visibility": "visible",
                    "criticality": "normal",
                    "value_state": "gap",
                    "address_ref": pid,
                }
            )

        page_obj: dict[str, Any] = {
            "page": pno,
            "width_mpt": w_mpt,
            "height_mpt": h_mpt,
            "rotation": rot,
            "blocks": page_blocks,
        }
        if isinstance(part.get("global_modifiers"), list) and part["global_modifiers"]:
            page_obj["global_modifiers"] = list(part["global_modifiers"])
        pages.append(page_obj)

    if not pages:
        pages.append({"page": 1, "width_mpt": 595000.0, "height_mpt": 842000.0, "rotation": 0, "blocks": []})

    prov = dict(meta.get("provenance") or {})
    prov.setdefault("generator", str(meta.get("generator") or "postgres-ir/1"))
    prov.setdefault("model", meta.get("model"))
    prov.setdefault("reviewer", meta.get("reviewer"))
    prov.setdefault("human_verified", bool(prov.get("human_verified", False)))
    prov.setdefault("discrepancies", list(prov.get("discrepancies") or []))

    return {
        "schema": "reference-snapshot/1",
        "snapshot_id": str(meta["snapshot_id"]),
        "source_sha": str(meta["source_sha"]),
        "family_id": str(meta["family_id"]),
        "cohort": str(meta.get("cohort") or "validation"),
        "status": str(meta.get("status") or "silver"),
        "provenance": prov,
        "pages": pages,
    }


def snapshot_to_amendments(
    before_snap: Mapping[str, Any],
    after_snap: Mapping[str, Any],
    *,
    reviewer: str,
) -> list[dict[str, Any]]:
    """Compute rev_amendment-compatible diff records between two reference-snapshot/1 versions."""
    rev = (reviewer or "").strip()
    if not rev:
        raise ValueError("reviewer_required")
    now = datetime.now(timezone.utc).isoformat()
    doc_id = str(after_snap.get("snapshot_id") or before_snap.get("snapshot_id") or "")
    before_pages = {int(p["page"]): p for p in before_snap.get("pages", ())}
    after_pages = {int(p["page"]): p for p in after_snap.get("pages", ())}
    amendments: list[dict[str, Any]] = []

    for pno in sorted(set(before_pages) | set(after_pages)):
        b_blocks = {str(b["block_id"]): b for b in before_pages.get(pno, {}).get("blocks", ())}
        a_blocks = {str(b["block_id"]): b for b in after_pages.get(pno, {}).get("blocks", ())}
        for bid, ab in sorted(a_blocks.items()):
            bb = b_blocks.get(bid, {})
            for field in ("text", "role", "visibility", "value_state"):
                if bb.get(field) != ab.get(field):
                    amendments.append(
                        {
                            "doc_id": doc_id,
                            "page": pno,
                            "block_id": bid,
                            "address_ref": ab.get("address_ref"),
                            "field": field,
                            "before": bb.get(field),
                            "after": ab.get(field),
                            "reviewer": rev,
                            "created_at": now,
                        }
                    )
            bt = {(int(c["row"]), int(c["col"])): c for c in (bb.get("table") or {}).get("cells", ())}
            at = {(int(c["row"]), int(c["col"])): c for c in (ab.get("table") or {}).get("cells", ())}
            for (rr, cc), ac in sorted(at.items()):
                bc = bt.get((rr, cc), {})
                for cfield in ("text", "value_state"):
                    if bc.get(cfield) != ac.get(cfield):
                        amendments.append(
                            {
                                "doc_id": doc_id,
                                "page": pno,
                                "block_id": bid,
                                "address_ref": ac.get("address_ref") or f"{bid}:r{rr}c{cc}",
                                "field": f"cell_{cfield}",
                                "row": rr,
                                "col": cc,
                                "before": bc.get(cfield),
                                "after": ac.get(cfield),
                                "reviewer": rev,
                                "created_at": now,
                            }
                        )
    return amendments
