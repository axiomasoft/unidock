"""Segment reassembly helpers for D18 host.read snapshots (`selector.kind == "segment"`).

Zero regexes, zero domain logic; fails closed to explicit unreadable gap blocks.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import json
from typing import Any

from adapters.extensions.base import DomainBlock


def is_segment_item(item: Mapping[str, Any]) -> bool:
    addr = item.get("address") if isinstance(item.get("address"), Mapping) else {}
    sel = addr.get("selector") if isinstance(addr.get("selector"), Mapping) else {}
    if sel.get("kind") == "segment":
        return True
    val = item.get("value") if isinstance(item.get("value"), Mapping) else {}
    seg = val.get("segment")
    return isinstance(seg, int) and not isinstance(seg, bool)


def segment_row_key(item: Mapping[str, Any]) -> str:
    val = item.get("value") if isinstance(item.get("value"), Mapping) else {}
    if val.get("row") is not None:
        return str(val["row"])
    addr = item.get("address") if isinstance(item.get("address"), Mapping) else {}
    sel = addr.get("selector") if isinstance(addr.get("selector"), Mapping) else {}
    path = sel.get("path") if isinstance(sel.get("path"), Sequence) else ()
    return str(path[0]) if path else ""


def _gap_block(
    meta: dict[str, Any],
    page: int,
    row_key: str,
    reason: str,
    addr: dict[str, Any] | None,
) -> DomainBlock:
    pid = str(meta["part_id"] or f"p{page}")
    phys_row: int | str = int(row_key) if row_key.isdigit() else row_key
    return DomainBlock(
        block_id=f"{pid}-row{row_key}-gap",
        page=page,
        logical_page=page,
        role="unreadable",
        text=reason,
        address=addr,
        visibility=str(meta["visibility"]),
        metadata={**meta, "physical_row": phys_row, "gap_reason": reason},
    )


def _assemble_group(
    segs: Sequence[Mapping[str, Any]],
    meta: dict[str, Any],
    page: int,
    row_key: str,
) -> tuple[dict[str, Any] | None, DomainBlock | None]:
    first_addr = dict(segs[0]["address"]) if isinstance(segs[0].get("address"), Mapping) else None
    first_val = segs[0].get("value") if isinstance(segs[0].get("value"), Mapping) else {}
    record_sha = first_val.get("record")
    if not isinstance(record_sha, str) or len(record_sha) != 64:
        return None, _gap_block(meta, page, row_key, "corrupt_segment", first_addr)

    chunks: list[str] = []
    byte_offset = 0
    for expected_idx, seg in enumerate(segs):
        val = seg.get("value") if isinstance(seg.get("value"), Mapping) else {}
        frag = val.get("fragment")
        rng = val.get("range")
        is_last = expected_idx == len(segs) - 1
        if (
            val.get("segment") != expected_idx
            or val.get("record") != record_sha
            or not isinstance(frag, str)
            or not isinstance(rng, Sequence)
            or len(rng) != 2
        ):
            return None, _gap_block(meta, page, row_key, "corrupt_segment", first_addr)
        end_offset = byte_offset + len(frag.encode("utf-8"))
        if rng[0] != byte_offset or rng[1] != end_offset:
            return None, _gap_block(meta, page, row_key, "corrupt_segment", first_addr)
        if bool(val.get("last")) != is_last:
            return None, _gap_block(meta, page, row_key, "incomplete_segment", first_addr)
        chunks.append(frag)
        byte_offset = end_offset

    joined = "".join(chunks)
    if hashlib.sha256(joined.encode("utf-8")).hexdigest() != record_sha:
        return None, _gap_block(meta, page, row_key, "corrupt_segment", first_addr)
    try:
        decoded = json.loads(joined)
    except json.JSONDecodeError:
        return None, _gap_block(meta, page, row_key, "corrupt_segment", first_addr)
    if not isinstance(decoded, Mapping):
        return None, _gap_block(meta, page, row_key, "corrupt_segment", first_addr)
    if row_key.isdigit() and decoded.get("row") != int(row_key):
        return None, _gap_block(meta, page, row_key, "corrupt_segment", first_addr)
    seg_addrs = [dict(s["address"]) for s in segs if isinstance(s.get("address"), Mapping)]
    return {"address": first_addr, "value": dict(decoded), "_segment_addresses": seg_addrs}, None


def reassemble_part_items(
    part_items: Sequence[Mapping[str, Any]],
    meta: dict[str, Any],
    page: int,
) -> tuple[list[Mapping[str, Any]], list[DomainBlock]]:
    """Reassemble contiguous segment sequences and emit explicit gap blocks on failure."""
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    order: list[tuple[str, Any]] = []
    for item in part_items:
        if is_segment_item(item):
            rk = segment_row_key(item)
            if rk not in grouped:
                grouped[rk] = []
                order.append(("seg", rk))
            grouped[rk].append(item)
        else:
            order.append(("raw", item))

    resolved: list[Mapping[str, Any]] = []
    gap_blocks: list[DomainBlock] = []
    for kind, payload in order:
        if kind == "raw":
            resolved.append(payload)
            continue
        item, gap = _assemble_group(grouped[payload], meta, page, payload)
        if gap is not None:
            gap_blocks.append(gap)
        elif item is not None:
            resolved.append(item)
    return resolved, gap_blocks
