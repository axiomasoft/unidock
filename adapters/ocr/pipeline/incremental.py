"""Public re-export facade for incremental DAG recomputation and PG19 summary/link contracts."""

from __future__ import annotations

from adapters.ocr.pipeline.incremental_dag import (
    DagNode,
    IncrementalDag,
    IncrementalGraphPipeline,
    IncrementalGraphUpdate,
    IncrementalResult,
    _digest,
)
from adapters.ocr.pipeline.incremental_pg19 import (
    AnchorRecord,
    GraphLink,
    InMemoryPageSummaryStore,
    PageSummaryRow,
    PartGapRecord,
    Pg19BatchSqlBuilder,
    _is_sha256_hex,
)

__all__ = [
    "AnchorRecord",
    "DagNode",
    "GraphLink",
    "InMemoryPageSummaryStore",
    "IncrementalDag",
    "IncrementalGraphPipeline",
    "IncrementalGraphUpdate",
    "IncrementalResult",
    "PageSummaryRow",
    "PartGapRecord",
    "Pg19BatchSqlBuilder",
    "_digest",
    "_is_sha256_hex",
]
