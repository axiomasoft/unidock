"""Incremental DAG recomputation with early cutoff for Rev 1 -> Rev 2 revisions (18.7)."""
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
from typing import Any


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
