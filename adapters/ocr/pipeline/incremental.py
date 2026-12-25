"""Incremental DAG recomputation with early cutoff for Rev 1 -> Rev 2 revisions (18.7)
and persistent `lib_page_summary` / `fs.lib_link` / `fs.lib_anchor` / `lib_part` contracts.
"""
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
from typing import Any


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


def _is_sha256_hex(value: str) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    return all(ch in "0123456789abcdefABCDEF" for ch in value)


@dataclass(frozen=True)
class DagNode:
    node_id: str
    kind: str  # "page" | "aggregate"
    input_sha: str
    deps: tuple[str, ...]
    output_digest: str
    value: Any


@dataclass(frozen=True)
class IncrementalResult:
    nodes: dict[str, DagNode]
    reused: tuple[str, ...]
    recomputed: tuple[str, ...]
    cutoff: tuple[str, ...]


class IncrementalDag:
    """Tracks previous revision outputs to skip unchanged nodes and apply early cutoff."""

    def __init__(self, previous: Mapping[str, DagNode] | None = None):
        self.previous: dict[str, DagNode] = dict(previous or {})

    def _topo_order(self, all_ids: Sequence[str], deps_map: Mapping[str, Sequence[str]]) -> list[str]:
        visited: set[str] = set()
        visiting: set[str] = set()
        order: list[str] = []

        def dfs(nid: str) -> None:
            if nid in visited:
                return
            if nid in visiting:
                raise ValueError(f"dag_cycle:{nid}")
            visiting.add(nid)
            for dep in deps_map.get(nid, ()):
                if dep in all_ids:
                    dfs(dep)
            visiting.remove(nid)
            visited.add(nid)
            order.append(nid)

        for nid in sorted(all_ids):
            dfs(nid)
        return order

    def recompute(
        self,
        inputs: Mapping[str, str],
        compute_fn: Callable[[str, dict[str, Any]], Any],
        deps_map: Mapping[str, Sequence[str]] | None = None,
    ) -> IncrementalResult:
        """Recompute only invalidated nodes; stop propagation when output_digest matches Rev 1."""
        deps = {k: tuple(v) for k, v in (deps_map or {}).items()}
        all_ids = sorted(set(inputs) | set(deps))
        order = self._topo_order(all_ids, deps)

        nodes: dict[str, DagNode] = {}
        reused: list[str] = []
        recomputed: list[str] = []
        cutoff: list[str] = []
        changed_output: set[str] = set()

        for nid in order:
            node_deps = deps.get(nid, ())
            kind = "aggregate" if node_deps else "page"
            in_sha = inputs.get(nid) or _digest({d: nodes[d].output_digest for d in node_deps})
            prev = self.previous.get(nid)
            dep_output_changed = any(d in changed_output for d in node_deps)

            if prev is not None and prev.input_sha == in_sha and prev.deps == node_deps and not dep_output_changed:
                nodes[nid] = prev
                reused.append(nid)
                continue

            dep_values = {d: nodes[d].value for d in node_deps}
            value = compute_fn(nid, dep_values)
            out_digest = _digest(value)
            nodes[nid] = DagNode(nid, kind, in_sha, node_deps, out_digest, value)
            recomputed.append(nid)

            if prev is not None and prev.output_digest == out_digest:
                # Early cutoff: downstream dependents see an identical semantic output.
                cutoff.append(nid)
            else:
                changed_output.add(nid)

        return IncrementalResult(nodes, tuple(reused), tuple(recomputed), tuple(cutoff))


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


@dataclass(frozen=True)
class IncrementalGraphUpdate:
    summary_rows: tuple[PageSummaryRow, ...]
    early_cutoff_pages: tuple[int, ...]
    structurally_changed_pages: tuple[int, ...]
    recomputed_links: tuple[GraphLink, ...]
    reused_links: tuple[GraphLink, ...]


class InMemoryPageSummaryStore:
    """In-memory enforcement mirror of PG 19 `lib_summary_blob`, `lib_page_summary`,
    `lib_anchor`, `lib_link`, and `lib_part` gap constraints."""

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
        # PG 19 `ON CONFLICT (summary_sha) DO SELECT` semantics.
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
            if prev.summary_sha == summary_sha:
                changed = prev.changed_epoch
            else:
                changed = verified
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
        if not (1 <= max_depth <= 2048):
            raise ValueError(f"invalid_max_depth:{max_depth}")
        adj: dict[str, list[str]] = {}
        for lk in self.links.values():
            if lk.src == snap and lk.dst == snap and lk.relation == relation:
                adj.setdefault(lk.a, []).append(lk.b)
        for targets in adj.values():
            targets.sort()
        out: list[tuple[str, int, bool]] = []
        queue: deque[tuple[str, int, frozenset[str]]] = deque([(start_ref, 0, frozenset((start_ref,)))])
        while queue:
            node, depth, path = queue.popleft()
            out.append((node, depth, False))
            if depth >= max_depth:
                continue
            for nxt in adj.get(node, ()):
                if nxt in path:
                    out.append((nxt, depth + 1, True))
                    continue
                queue.append((nxt, depth + 1, path | {nxt}))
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


class IncrementalGraphPipeline:
    """Salsa-style early cutoff orchestrator over `InMemoryPageSummaryStore`."""

    def __init__(self, store: InMemoryPageSummaryStore | None = None) -> None:
        self.store = store if store is not None else InMemoryPageSummaryStore()
        self._edge_cache: dict[tuple[str, int, int], list[GraphLink]] = {}

    def sync_and_link(
        self,
        snap: str,
        summaries: Sequence[Any],
        *,
        epoch: int,
        link_pair_fn: Callable[[Any, Any], Sequence[GraphLink]],
        schema_v: int = 1,
    ) -> IncrementalGraphUpdate:
        rows: list[PageSummaryRow] = []
        cutoff_pages: list[int] = []
        changed_pages: set[int] = set()
        anchors: list[AnchorRecord] = []

        for s in summaries:
            raw_graph = s.to_graph_summary_bytes()
            sha = self.store.put_summary_blob(schema_v, raw_graph)
            row = self.store.upsert_page_summary(
                snap=snap,
                part=s.part,
                page_no=s.page_no,
                summary_sha=sha,
                input_fingerprint=s.input_fingerprint,
                epoch=epoch,
            )
            rows.append(row)
            anchors.append(
                AnchorRecord(
                    snap=snap,
                    ref=s.anchor_ref,
                    part=s.part,
                    n=0,
                    locator={"kind": "page", "page_no": s.page_no},
                )
            )
            if row.early_cutoff:
                cutoff_pages.append(s.page_no)
            elif row.changed_epoch == epoch:
                changed_pages.add(s.page_no)

        self.store.register_anchors(anchors)
        recomputed: list[GraphLink] = []
        reused: list[GraphLink] = []

        for left, right in zip(summaries, summaries[1:]):
            pair_key = (snap, left.page_no, right.page_no)
            if (
                pair_key in self._edge_cache
                and left.page_no not in changed_pages
                and right.page_no not in changed_pages
            ):
                reused.extend(self._edge_cache[pair_key])
                continue
            new_links = list(link_pair_fn(left, right))
            self._edge_cache[pair_key] = new_links
            recomputed.extend(new_links)

        if recomputed:
            self.store.commit_links(recomputed)

        return IncrementalGraphUpdate(
            summary_rows=tuple(rows),
            early_cutoff_pages=tuple(cutoff_pages),
            structurally_changed_pages=tuple(sorted(changed_pages)),
            recomputed_links=tuple(recomputed),
            reused_links=tuple(reused),
        )
