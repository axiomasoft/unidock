"""Guarded JSONL training dataset export for estimates (D12/D15)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import json
import os
from pathlib import Path
import shutil
from typing import Any

from adapters.extensions.base import guard_domain_training_cohort


def export_training_dataset(
    examples: Sequence[Mapping[str, Any]],
    output_dir: Path | str,
) -> dict[str, Any]:
    """Exports guarded JSONL training splits atomically with a SHA-256 manifest."""
    guard_domain_training_cohort(examples)
    out = Path(output_dir)
    if out.exists():
        raise FileExistsError(f"dataset output directory already exists: {out}")

    splits: dict[str, list[dict[str, Any]]] = {"columns": [], "rows": [], "totals": []}
    for ex in examples:
        family_id = str(ex["family_id"])
        cohort = str(ex["cohort"])
        for item in ex.get("column_examples", ()):
            splits["columns"].append({"family_id": family_id, "cohort": cohort, **dict(item)})
        for item in ex.get("row_examples", ()):
            splits["rows"].append({"family_id": family_id, "cohort": cohort, **dict(item)})
        for item in ex.get("total_examples", ()):
            splits["totals"].append({"family_id": family_id, "cohort": cohort, **dict(item)})

    for records in splits.values():
        records.sort(key=lambda rec: (rec["family_id"], json.dumps(rec, ensure_ascii=False, sort_keys=True)))

    out.parent.mkdir(parents=True, exist_ok=True)
    partial = out.with_name(f"{out.name}.partial")
    if partial.exists():
        shutil.rmtree(partial)
    partial.mkdir(mode=0o700)
    try:
        files_meta: dict[str, dict[str, Any]] = {}
        for name, records in splits.items():
            path = partial / f"{name}.jsonl"
            payload = "".join(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n" for rec in records)
            data = payload.encode("utf-8")
            path.write_bytes(data)
            files_meta[path.name] = {
                "count": len(records),
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }

        manifest = {
            "schema_version": 1,
            "module_family": "estimates_domain",
            "schema": "estimates-training-dataset/1",
            "families": sorted({str(ex["family_id"]) for ex in examples}),
            "files": files_meta,
        }
        manifest_path = partial / "dataset_manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.replace(partial, out)
    except BaseException:
        if partial.exists():
            shutil.rmtree(partial)
        raise
    return manifest
