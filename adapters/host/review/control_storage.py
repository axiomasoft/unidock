"""Read-only storage bloat, TTL run-store, and scale telemetry builder for /v1/control/storage."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ops.run_store import DiagnosticRunStore
from ops.scale_telemetry import build_monthly_partition_plan, estimate_scale_projection


def build_storage_telemetry(run_store_dir: Path) -> dict[str, Any]:
    """Assemble a read-only `control-storage/1` payload without opening PostgreSQL."""
    run_stats = DiagnosticRunStore(Path(run_store_dir)).summary_stats()
    projection = estimate_scale_projection()
    part_plan = build_monthly_partition_plan(months=12, dry_run=True)
    return {
        "schema": "control-storage/1",
        "retention_policy_default": "keep",
        "pg_bloat_available": False,
        "delivery_table_note": projection["delivery_table_note"],
        "run_store": run_stats,
        "scale_projection": projection["tiers"],
        "partition_plan_tables": part_plan["tables"],
    }
