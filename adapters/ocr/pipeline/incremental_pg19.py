"""Persistent `lib_page_summary`, `fs.lib_link`, `fs.lib_anchor`, and `lib_part` PG19 contracts."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import hashlib
from typing import Any


def _is_sha256_hex(value: str) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    return all(ch in "0123456789abcdefABCDEF" for ch in value)


@dataclass(frozen=True)
class AnchorRecord:
    """Matches `fs.lib_anchor(snap, ref, part, n, locator)` in `migrations/pg19/001_lib.sql`."""

    snap: str
    ref: str
    part: str
    n: int
    locator: Mapping[str, Any]

    def to_sql_params(self) -> dict[str, Any]:
        return {
            "snap": self.snap,
            "ref": self.ref,
            "part": self.part,
            "n": self.n,
            "locator": dict(self.locator),
        }


@dataclass(frozen=True)
class GraphLink:
    """Strictly matches `fs.lib_link(src, a, dst, b, relation, method, certainty)`."""

    src: str
    a: str
    dst: str
    b: str
    relation: str
    method: str
    certainty: float

    def __post_init__(self) -> None:
        if not _is_sha256_hex(self.method):
            raise ValueError(f"invalid_method_sha256:{self.method}")
        if not (0.0 <= float(self.certainty) <= 1.0):
            raise ValueError(f"certainty_out_of_range:{self.certainty}")

    def to_fs_link_row(self) -> dict[str, Any]:
        return {
            "src": self.src,
            "a": self.a,
            "dst": self.dst,
            "b": self.b,
            "relation": self.relation,
            "method": self.method.lower(),
            "certainty": round(max(0.0, min(1.0, float(self.certainty))), 6),
        }


@dataclass(frozen=True)
class PartGapRecord:
    """Matches `fs.lib_part` CHECK constraint for `state='gap'` (requires `blocks` and `proof`)."""

    snap: str
    part: str
    ordinal: int
    locator: Mapping[str, Any]
    acl: str
    reason: str
    proof: str
    blocks: int = 0
    state: str = "gap"

    def __post_init__(self) -> None:
        if self.state != "gap":
            raise ValueError(f"invalid_gap_state:{self.state}")
        if not self.reason or not self.reason.strip():
            raise ValueError("gap_reason_required")
        if self.blocks is None or self.blocks < 0:
            raise ValueError("gap_blocks_non_negative_required")
        if not _is_sha256_hex(self.proof):
            raise ValueError(f"invalid_gap_proof_sha256:{self.proof}")

    def to_fs_part_row(self) -> dict[str, Any]:
        return {
            "snap": self.snap,
            "part": self.part,
            "ordinal": self.ordinal,
            "locator": dict(self.locator),
            "acl": self.acl,
            "state": self.state,
            "reason": self.reason,
            "blocks": self.blocks,
            "proof": self.proof.lower(),
        }


@dataclass(frozen=True)
class PageSummaryRow:
    """Matches `fs.lib_page_summary` columns in `migrations/pg19/012_ir_overlays_graph_search.sql`."""

    snap: str
    part: str
    page_no: int
    summary_sha: str
    input_fingerprint: str
    verified_epoch: int
    changed_epoch: int
    early_cutoff: bool


class InMemoryPageSummaryStore:
    """In-memory enforcement mirror of PG 19 summary, anchor, link, and gap constraints."""

    def __init__(self) -> None:
        self.summary_blobs: dict[str, tuple[int, bytes]] = {}
        self.page_summaries: dict[tuple[str, str, int], PageSummaryRow] = {}
        self.anchors: dict[tuple[str, str], AnchorRecord] = {}
        self.links: dict[tuple[str, str, str, str, str, str], GraphLink] = {}
        self.part_gaps: dict[tuple[str, str], PartGapRecord] = {}

    def put_summary_blob(self, schema_v: int, raw_bytes: bytes) -> str:
        if not raw_bytes or len(raw_bytes) > 1_048_576:
            raise ValueError("summary_blob_size_out_of_bounds")
        sha = hashlib.sha256(raw_bytes).hexdigest()
        if sha not in self.summary_blobs:
            self.summary_blobs[sha] = (int(schema_v), bytes(raw_bytes))
        return sha

    def upsert_page_summary(
        self,
        snap: str,
        part: str,
        page_no: int,
        summary_sha: str,
        input_fingerprint: str,
        epoch: int,
    ) -> PageSummaryRow:
        if summary_sha not in self.summary_blobs:
            raise ValueError(f"missing_summary_blob:{summary_sha}")
        if not _is_sha256_hex(input_fingerprint):
            raise ValueError(f"invalid_input_fingerprint:{input_fingerprint}")
        if epoch < 1:
            raise ValueError("epoch_must_be_ge_1")
        key = (snap, part, int(page_no))
        prev = self.page_summaries.get(key)
        if prev is None:
            row = PageSummaryRow(
                snap=snap,
                part=part,
                page_no=int(page_no),
                summary_sha=summary_sha,
                input_fingerprint=input_fingerprint,
                verified_epoch=epoch,
                changed_epoch=epoch,
                early_cutoff=False,
            )
        else:
            verified = max(prev.verified_epoch, epoch)
            changed = prev.changed_epoch if prev.summary_sha == summary_sha else verified
            row = PageSummaryRow(
                snap=snap,
                part=part,
                page_no=int(page_no),
                summary_sha=summary_sha,
                input_fingerprint=input_fingerprint,
                verified_epoch=verified,
                changed_epoch=changed,
                early_cutoff=(changed < verified),
            )
        self.page_summaries[key] = row
        return row

    def register_anchors(self, anchors: Iterable[AnchorRecord]) -> int:
        added = 0
        for rec in anchors:
            key = (rec.snap, rec.ref)
            if key not in self.anchors:
                self.anchors[key] = rec
                added += 1
        return added

    def commit_links(self, links: Iterable[GraphLink]) -> int:
        items = list(links)
        for lk in items:
            if (lk.src, lk.a) not in self.anchors:
                raise ValueError(f"missing_lib_anchor:{lk.src}:{lk.a}")
            if (lk.dst, lk.b) not in self.anchors:
                raise ValueError(f"missing_lib_anchor:{lk.dst}:{lk.b}")
        added = 0
        for lk in items:
            key = (lk.src, lk.a, lk.dst, lk.b, lk.relation, lk.method.lower())
            if key not in self.links:
                self.links[key] = lk
                added += 1
        return added

    def record_part_gap(self, gap: PartGapRecord) -> None:
        self.part_gaps[(gap.snap, gap.part)] = gap

    def links_for_snap(self, snap: str, relation: str | None = None) -> list[GraphLink]:
        return [
            lk
            for lk in self.links.values()
            if lk.src == snap and (relation is None or lk.relation == relation)
        ]

    def traverse_links_cycle_safe(
        self,
        snap: str,
        start_ref: str,
        relation: str,
        *,
        max_depth: int = 2048,
    ) -> list[tuple[str, int, bool]]:
        """O(V + E) iterative 3-color cycle-safe traversal avoiding exponential DAG blowup."""
        if not (1 <= max_depth <= 2048):
            raise ValueError(f"invalid_max_depth:{max_depth}")
        adj: dict[str, list[str]] = {}
        for lk in self.links.values():
            if lk.src == snap and lk.dst == snap and lk.relation == relation:
                adj.setdefault(lk.a, []).append(lk.b)
        for targets in adj.values():
            targets.sort()

        out: list[tuple[str, int, bool]] = [(start_ref, 0, False)]
        # 1 = currently on active DFS path (cycle back-edge target), 2 = fully explored.
        state: dict[str, int] = {start_ref: 1}
        stack: list[tuple[str, int, int]] = [(start_ref, 0, 0)]
        while stack:
            node, depth, idx = stack[-1]
            neighbors = adj.get(node, ())
            if depth >= max_depth or idx >= len(neighbors):
                stack.pop()
                state[node] = 2
                continue
            stack[-1] = (node, depth, idx + 1)
            nxt = neighbors[idx]
            nxt_state = state.get(nxt, 0)
            if nxt_state == 1:
                out.append((nxt, depth + 1, True))
                continue
            if nxt_state == 2:
                continue
            state[nxt] = 1
            out.append((nxt, depth + 1, False))
            stack.append((nxt, depth + 1, 0))
        return out


class Pg19BatchSqlBuilder:
    """Canonical PostgreSQL 19 SQL templates strictly aligned with migrations 001 & 012."""

    UPSERT_SUMMARY_BLOB = (
        "INSERT INTO fs.lib_summary_blob(summary_sha, schema_v, raw_size, codec, body, packed_sha) "
        "VALUES ($1, $2, $3, $4, $5, $6) "
        "ON CONFLICT (summary_sha) DO SELECT RETURNING summary_sha::bytea"
    )
    UPSERT_PAGE_SUMMARY = (
        "INSERT INTO fs.lib_page_summary("
        "snap, part, page_no, summary_sha, input_fingerprint, verified_epoch, changed_epoch"
        ") VALUES ($1, $2, $3, $4, $5, $6, $6) "
        "ON CONFLICT (snap, part, page_no) DO UPDATE SET "
        "input_fingerprint = EXCLUDED.input_fingerprint, "
        "verified_epoch = GREATEST(fs.lib_page_summary.verified_epoch, EXCLUDED.verified_epoch), "
        "changed_epoch = CASE "
        "WHEN fs.lib_page_summary.summary_sha = EXCLUDED.summary_sha "
        "THEN fs.lib_page_summary.changed_epoch "
        "ELSE GREATEST(fs.lib_page_summary.verified_epoch, EXCLUDED.verified_epoch) END, "
        "summary_sha = EXCLUDED.summary_sha, updated_at = clock_timestamp() "
        "RETURNING summary_sha::bytea, verified_epoch, changed_epoch"
    )
    INSERT_ANCHOR = (
        "INSERT INTO fs.lib_anchor(snap, ref, part, n, locator) "
        "VALUES ($1, $2, $3, $4, $5) ON CONFLICT (snap, ref) DO NOTHING"
    )
    INSERT_LINK = (
        "INSERT INTO fs.lib_link(src, a, dst, b, relation, method, certainty) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7) "
        "ON CONFLICT (src, a, dst, b, relation, method) DO NOTHING"
    )
    UPSERT_PART_GAP = (
        "INSERT INTO fs.lib_part(snap, part, ordinal, locator, acl, state, reason, blocks, proof) "
        "VALUES ($1, $2, $3, $4, $5, 'gap', $6, 0, $7) "
        "ON CONFLICT (snap, part) DO UPDATE SET "
        "state = 'gap', reason = EXCLUDED.reason, blocks = 0, proof = EXCLUDED.proof"
    )
    TRAVERSE_LINKS_CYCLE = (
        "WITH RECURSIVE chain(ref, depth) AS ("
        "SELECT $2::fs.ident, 0 "
        "UNION ALL "
        "SELECT l.b, c.depth + 1 FROM chain c "
        "JOIN fs.lib_link l ON l.src = $1 AND l.dst = $1 AND l.a = c.ref AND l.relation = $3 "
        "WHERE c.depth < $4"
        ") CYCLE ref SET is_cycle USING path "
        "SELECT ref::text, depth, is_cycle FROM chain ORDER BY depth, ref"
    )


__all__ = [
    "AnchorRecord",
    "GraphLink",
    "InMemoryPageSummaryStore",
    "PageSummaryRow",
    "PartGapRecord",
    "Pg19BatchSqlBuilder",
    "_is_sha256_hex",
]
