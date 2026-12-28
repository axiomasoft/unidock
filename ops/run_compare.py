"""Structured diagnostic run metrics and strict veto-vector comparison helpers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

SCHEMA = "diagnostic-run-summary/1"


@dataclass(frozen=True)
class RunMetrics:
    """Structured run outcome counters used by strict veto-vector comparison."""

    wrong_address: int = 0
    critical_mismatches: int = 0
    topology_diffs: int = 0
    missing_blocks: int = 0
    native_gaps: int = 0
    extra_blocks: int = 0
    matched_blocks: int = 0
    duration_ms: int = 0

    def veto_vector(self) -> tuple[int, int, int, int, int]:
        return (
            self.wrong_address,
            self.critical_mismatches,
            self.topology_diffs,
            self.missing_blocks,
            self.native_gaps,
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "wrong_address": self.wrong_address,
            "critical_mismatches": self.critical_mismatches,
            "topology_diffs": self.topology_diffs,
            "missing_blocks": self.missing_blocks,
            "native_gaps": self.native_gaps,
            "extra_blocks": self.extra_blocks,
            "matched_blocks": self.matched_blocks,
            "duration_ms": self.duration_ms,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> RunMetrics:
        return cls(
            wrong_address=int(raw.get("wrong_address", 0)),
            critical_mismatches=int(raw.get("critical_mismatches", 0)),
            topology_diffs=int(raw.get("topology_diffs", 0)),
            missing_blocks=int(raw.get("missing_blocks", 0)),
            native_gaps=int(raw.get("native_gaps", 0)),
            extra_blocks=int(raw.get("extra_blocks", 0)),
            matched_blocks=int(raw.get("matched_blocks", 0)),
            duration_ms=int(raw.get("duration_ms", 0)),
        )


@dataclass(frozen=True)
class RunRecord:
    """Immutable run summary stored in `summary.json`."""

    doc_id: str
    run_id: str
    date_bucket: str
    created_at: str
    outcome: str
    engine_versions: dict[str, str] = field(default_factory=dict)
    source_sha: str = ""
    ref_status: str = "silver"
    pinned: bool = False
    metrics: RunMetrics = field(default_factory=RunMetrics)
    artifact_count: int = 0
    total_bytes: int = 0

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "doc_id": self.doc_id,
            "run_id": self.run_id,
            "date_bucket": self.date_bucket,
            "created_at": self.created_at,
            "outcome": self.outcome,
            "ref_status": self.ref_status,
            "pinned": self.pinned,
            "source_sha": self.source_sha,
            "engine_versions": dict(sorted(self.engine_versions.items())),
            "metrics": self.metrics.to_dict(),
            "artifact_count": self.artifact_count,
            "total_bytes": self.total_bytes,
        }


def _run_sort_key(rec: Mapping[str, Any]) -> tuple[Any, ...]:
    metrics = RunMetrics.from_mapping(rec.get("metrics") or {})
    return (
        0 if metrics.wrong_address == 0 else 1,
        metrics.wrong_address,
        metrics.critical_mismatches,
        metrics.topology_diffs,
        metrics.missing_blocks,
        metrics.native_gaps,
        -metrics.matched_blocks,
        metrics.extra_blocks,
        metrics.duration_ms,
        str(rec.get("run_id") or ""),
    )


def _extract_metrics_and_id(run: RunRecord | Mapping[str, Any]) -> tuple[str, RunMetrics]:
    if isinstance(run, RunRecord):
        return run.run_id, run.metrics
    candidate = run.get("metrics")
    raw_metrics: Mapping[str, Any] = candidate if isinstance(candidate, Mapping) else run
    return str(run.get("run_id") or ""), RunMetrics.from_mapping(raw_metrics)


def compare_runs(run_a: RunRecord | Mapping[str, Any], run_b: RunRecord | Mapping[str, Any]) -> dict[str, Any]:
    """Compare two runs using strict veto-vector priority."""
    id_a, m_a = _extract_metrics_and_id(run_a)
    id_b, m_b = _extract_metrics_and_id(run_b)
    key_a = _run_sort_key({"run_id": id_a, "metrics": m_a.to_dict()})
    key_b = _run_sort_key({"run_id": id_b, "metrics": m_b.to_dict()})
    winner = id_a if key_a[:8] < key_b[:8] else (id_b if key_b[:8] < key_a[:8] else "tie")
    reason = "tie"
    labels = (
        "wrong_address_veto",
        "wrong_address",
        "critical_mismatches",
        "topology_diffs",
        "missing_blocks",
        "native_gaps",
        "matched_blocks",
        "extra_blocks",
        "duration_ms",
    )
    for idx, label in enumerate(labels):
        if key_a[idx] != key_b[idx]:
            reason = label
            break
    deltas = {k: getattr(m_b, k) - getattr(m_a, k) for k in m_a.to_dict()}
    return {
        "schema": "run-comparison/1",
        "run_a": id_a,
        "run_b": id_b,
        "winner": winner,
        "reason": reason,
        "veto_a": list(m_a.veto_vector()),
        "veto_b": list(m_b.veto_vector()),
        "deltas": deltas,
    }


def select_best_run(runs: Iterable[RunRecord | Mapping[str, Any]]) -> dict[str, Any]:
    """Select the best run under strict veto priority; fail closed if all have `wrong_address > 0`."""
    materialized = [_extract_metrics_and_id(r) for r in runs]
    if not materialized:
        return {"schema": "run-selection/1", "status": "empty", "selected": None, "vetoed": []}
    eligible = [(rid, m) for rid, m in materialized if m.wrong_address == 0]
    vetoed = [rid for rid, m in materialized if m.wrong_address > 0]
    if not eligible:
        return {
            "schema": "run-selection/1",
            "status": "all_vetoed",
            "selected": None,
            "vetoed": sorted(vetoed),
        }
    ranked = sorted(
        eligible,
        key=lambda item: _run_sort_key({"run_id": item[0], "metrics": item[1].to_dict()}),
    )
    best_id, best_metrics = ranked[0]
    return {
        "schema": "run-selection/1",
        "status": "selected",
        "selected": best_id,
        "selected_veto_vector": list(best_metrics.veto_vector()),
        "vetoed": sorted(vetoed),
        "candidates": len(materialized),
    }
