"""Incremental DAG recomputation with early cutoff and Salsa-style graph pipeline."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from adapters.ocr.pipeline.incremental_pg19 import (
    AnchorRecord,
    GraphLink,
    InMemoryPageSummaryStore,
    PageSummaryRow,
)


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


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


@dataclass(frozen=True)
class IncrementalGraphUpdate:
    summary_rows: tuple[PageSummaryRow, ...]
    early_cutoff_pages: tuple[int, ...]
    structurally_changed_pages: tuple[int, ...]
    recomputed_links: tuple[GraphLink, ...]
    reused_links: tuple[GraphLink, ...]


class IncrementalDag:
    """Tracks previous revision outputs to skip unchanged nodes and apply early cutoff."""

    def __init__(self, previous: Mapping[str, DagNode] | None = None):
        self.previous: dict[str, DagNode] = dict(previous or {})

    def _topo_order(self, all_ids: Sequence[str], deps_map: Mapping[str, Sequence[str]]) -> list[str]:
        id_set = set(all_ids)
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
                if dep in id_set:
                    dfs(dep)
            visiting.remove(nid)
            visited.add(nid)
            order.append(nid)

        for nid in sorted(id_set):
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
                cutoff.append(nid)
            else:
                changed_output.add(nid)

        return IncrementalResult(nodes, tuple(reused), tuple(recomputed), tuple(cutoff))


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

        for left, right in zip(summaries, summaries[1:], strict=False):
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


__all__ = [
    "DagNode",
    "IncrementalDag",
    "IncrementalGraphPipeline",
    "IncrementalGraphUpdate",
    "IncrementalResult",
    "_digest",
]
