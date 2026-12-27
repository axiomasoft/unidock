"""Guarded JSONL training dataset export for estimates (D12/D15)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.extensions.linear_head import export_guarded_jsonl_dataset

_ESTIMATE_SPLIT_EXTRACTORS = {
    "columns": lambda ex: ex.get("column_examples", ()),
    "rows": lambda ex: ex.get("row_examples", ()),
    "totals": lambda ex: ex.get("total_examples", ()),
}


def export_training_dataset(
    examples: Sequence[Mapping[str, Any]],
    output_dir: Path | str,
) -> dict[str, Any]:
    """Exports guarded JSONL training splits atomically with a SHA-256 manifest."""
    return export_guarded_jsonl_dataset(
        examples,
        output_dir,
        module_family="estimates_domain",
        dataset_schema="estimates-training-dataset/1",
        split_extractors=_ESTIMATE_SPLIT_EXTRACTORS,
    )
