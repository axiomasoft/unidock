"""Dry-run scale growth estimator and monthly partitioning plan for PostgreSQL 19.

Uses exact Decimal arithmetic (no binary float) for byte/GiB projections.
Note: The live PG19 event delivery outbox table is `fs.wrk_delivery`
(referenced as `hst_delivery` in T25 design prose).
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from ops.run_store import DiagnosticRunStore

_BYTES_PER_GIB = Decimal(1024**3)
_DEFAULT_DOC_COUNTS = (100_000, 500_000, 1_000_000)


@dataclass(frozen=True)
class ScaleAssumptions:
    """Typed storage sizing parameters for 100k/500k/1M document projections."""

    avg_parts_per_doc: int = 8
    avg_blocks_per_part: int = 4
    avg_block_stored_bytes: int = 12_288
    avg_runs_per_doc: int = 3
    jobs_per_doc_run: int = 10
    attempts_per_job: int = 2
    deliveries_per_doc_run: int = 16
    wrk_job_row_bytes: int = 512
    wrk_attempt_row_bytes: int = 768
    wrk_delivery_row_bytes: int = 256


def _to_gib_str(num_bytes: int) -> str:
    return str((Decimal(num_bytes) / _BYTES_PER_GIB).quantize(Decimal("0.01")))


def estimate_scale_projection(
    doc_counts: Sequence[int] = _DEFAULT_DOC_COUNTS,
    *,
    assumptions: ScaleAssumptions | None = None,
) -> dict[str, Any]:
    """Compute exact row/byte/GiB growth estimates with and without snapshot compaction."""
    cfg = assumptions if assumptions is not None else ScaleAssumptions()
    tiers: list[dict[str, Any]] = []
    for docs in doc_counts:
        if docs <= 0:
            raise ValueError(f"invalid_doc_count:{docs}")
        active_blocks = docs * cfg.avg_parts_per_doc * cfg.avg_blocks_per_part
        uncompacted_blocks = active_blocks * cfg.avg_runs_per_doc
        active_block_bytes = active_blocks * cfg.avg_block_stored_bytes
        uncompacted_block_bytes = uncompacted_blocks * cfg.avg_block_stored_bytes
        reclaimable_bytes = uncompacted_block_bytes - active_block_bytes

        wrk_job_rows = docs * cfg.avg_runs_per_doc * cfg.jobs_per_doc_run
        wrk_attempt_rows = wrk_job_rows * cfg.attempts_per_job
        wrk_delivery_rows = docs * cfg.avg_runs_per_doc * cfg.deliveries_per_doc_run

        wrk_job_bytes = wrk_job_rows * cfg.wrk_job_row_bytes
        wrk_attempt_bytes = wrk_attempt_rows * cfg.wrk_attempt_row_bytes
        wrk_delivery_bytes = wrk_delivery_rows * cfg.wrk_delivery_row_bytes

        tiers.append(
            {
                "documents": int(docs),
                "runs_per_doc": cfg.avg_runs_per_doc,
                "active_block_bytes": active_block_bytes,
                "active_block_gib": _to_gib_str(active_block_bytes),
                "uncompacted_block_bytes": uncompacted_block_bytes,
                "uncompacted_block_gib": _to_gib_str(uncompacted_block_bytes),
                "reclaimable_block_bytes": reclaimable_bytes,
                "reclaimable_block_gib": _to_gib_str(reclaimable_bytes),
                "wrk_job_rows": wrk_job_rows,
                "wrk_job_bytes": wrk_job_bytes,
                "wrk_job_gib": _to_gib_str(wrk_job_bytes),
                "wrk_attempt_rows": wrk_attempt_rows,
                "wrk_attempt_bytes": wrk_attempt_bytes,
                "wrk_attempt_gib": _to_gib_str(wrk_attempt_bytes),
                "wrk_delivery_rows": wrk_delivery_rows,
                "wrk_delivery_bytes": wrk_delivery_bytes,
                "wrk_delivery_gib": _to_gib_str(wrk_delivery_bytes),
                "journal_total_gib": _to_gib_str(wrk_job_bytes + wrk_attempt_bytes + wrk_delivery_bytes),
            }
        )
    return {
        "schema": "scale-projection/1",
        "delivery_table_note": "fs.wrk_delivery (hst_delivery in design docs)",
        "tiers": tiers,
    }


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def build_monthly_partition_plan(
    *,
    months: int = 12,
    start_year: int = 2026,
    start_month: int = 1,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Generate a dry-run monthly RANGE partitioning blueprint for future migration 017+."""
    if not dry_run:
        raise ValueError("partition_plan_is_dry_run_only")
    if months < 1 or months > 60 or not (1 <= start_month <= 12):
        raise ValueError("invalid_partition_window")
    tables = ("fs.wrk_job", "fs.wrk_attempt", "fs.wrk_delivery")
    partitions: list[dict[str, str]] = []
    cur_y, cur_m = start_year, start_month
    for _ in range(months):
        nxt_y, nxt_m = _next_month(cur_y, cur_m)
        suffix = f"{cur_y:04d}_{cur_m:02d}"
        lower = f"{cur_y:04d}-{cur_m:02d}-01T00:00:00Z"
        upper = f"{nxt_y:04d}-{nxt_m:02d}-01T00:00:00Z"
        for tbl in tables:
            short = tbl.split(".", 1)[1]
            partitions.append(
                {
                    "table": tbl,
                    "partition": f"{tbl}_{suffix}",
                    "range_from": lower,
                    "range_to": upper,
                    "ddl": (
                        f"CREATE TABLE {tbl}_{suffix} PARTITION OF {short}_partitioned "
                        f"FOR VALUES FROM ('{lower}') TO ('{upper}');"
                    ),
                }
            )
        cur_y, cur_m = nxt_y, nxt_m
    return {
        "schema": "monthly-partition-plan/1",
        "dry_run": True,
        "target_migration": "017_wrk_monthly_partitions.sql (planned; 001..015 immutable)",
        "delivery_table_note": "fs.wrk_delivery (hst_delivery in design docs)",
        "tables": list(tables),
        "months": months,
        "partition_count": len(partitions),
        "partitions": partitions,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ops.scale_telemetry", description=__doc__)
    parser.add_argument(
        "--docs",
        type=int,
        nargs="+",
        default=list(_DEFAULT_DOC_COUNTS),
        help="Document counts to project (default: 100000 500000 1000000)",
    )
    parser.add_argument("--partition-months", type=int, default=12)
    parser.add_argument("--run-store", type=Path, default=None)
    args = parser.parse_args(argv)
    payload: dict[str, Any] = {
        "projection": estimate_scale_projection(args.docs),
        "partition_plan": build_monthly_partition_plan(months=args.partition_months),
    }
    if args.run_store is not None:
        payload["run_store"] = DiagnosticRunStore(args.run_store).summary_stats()
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
