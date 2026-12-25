"""Aggregate host efficiency telemetry calculator & validator (Stage 21.7).

Exports privacy-safe aggregate metrics (N, r_sha, r_fam, c_rev, disk_expansion_ratio)
matching schemas/host/v1/telemetry-v1.json so external hosts can compute break-even r*
and cost per accepted document (CPA) without exposing PII or raw document bytes.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import sys
from typing import Any, Sequence

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = ROOT / "schemas/host/v1/telemetry-v1.json"


def compute_breakeven_r_star(
    fixed_cost_usd8: int,
    var_new_usd8: int,
    var_repeat_usd8: int,
    baseline_doc_cost_usd8: int,
    n_docs: int,
) -> float | None:
    """Break-even repeat fraction r* where total cost equals baseline cost.

    Fixed/N + (1 - r*) * var_new + r* * var_repeat = baseline
    => r* = (fixed/N + var_new - baseline) / (var_new - var_repeat)
    """
    if n_docs <= 0:
        return None
    savings_per_repeat = var_new_usd8 - var_repeat_usd8
    if savings_per_repeat <= 0:
        return None
    amortized_fixed = fixed_cost_usd8 / float(n_docs)
    return round((amortized_fixed + var_new_usd8 - baseline_doc_cost_usd8) / float(savings_per_repeat), 6)


def compute_cpa_usd8(total_spend_usd8: int, accepted_docs: int) -> int | None:
    """Cost per accepted document in USD-8 integer units."""
    if accepted_docs <= 0:
        return None
    return int(round(total_spend_usd8 / accepted_docs))


def compute_host_telemetry(
    events: Sequence[dict[str, Any]],
    *,
    window_start: str,
    window_end: str,
    stored_bytes: int,
    economics: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Compute host-telemetry/1 aggregate payload from document ingestion records."""
    n = len(events)
    unique_shas: set[str] = set()
    families: dict[str, set[str]] = defaultdict(set)
    originals_bytes = 0
    for ev in events:
        sha = str(ev["sha256"])
        fam = str(ev["family_id"])
        rev = str(ev.get("revision_id", sha))
        unique_shas.add(sha)
        families[fam].add(rev)
        originals_bytes += int(ev.get("bytes", 0))

    u_sha = len(unique_shas)
    u_fam = len(families)
    r_sha = 0.0 if n == 0 else round(1.0 - (u_sha / n), 6)
    r_fam = 0.0 if n == 0 else round(1.0 - (u_fam / n), 6)
    c_rev = 0.0 if u_fam == 0 else round(sum(len(revs) for revs in families.values()) / u_fam, 6)
    expansion = 0.0 if originals_bytes == 0 else round(stored_bytes / originals_bytes, 6)

    payload: dict[str, Any] = {
        "schema": "host-telemetry/1",
        "window_start": window_start,
        "window_end": window_end,
        "N": n,
        "unique_sha_count": u_sha,
        "unique_family_count": u_fam,
        "c_rev": c_rev,
        "r_sha": r_sha,
        "r_fam": r_fam,
        "originals_bytes": originals_bytes,
        "stored_bytes": stored_bytes,
        "disk_expansion_ratio": expansion,
        "r_star": None,
        "cpa_usd8": None,
    }
    if economics is not None:
        payload["r_star"] = compute_breakeven_r_star(
            fixed_cost_usd8=int(economics["fixed_cost_usd8"]),
            var_new_usd8=int(economics["var_new_usd8"]),
            var_repeat_usd8=int(economics["var_repeat_usd8"]),
            baseline_doc_cost_usd8=int(economics["baseline_doc_cost_usd8"]),
            n_docs=n,
        )
        payload["cpa_usd8"] = compute_cpa_usd8(
            total_spend_usd8=int(economics["total_spend_usd8"]),
            accepted_docs=int(economics["accepted_docs"]),
        )
    validate_telemetry(payload)
    return payload


def validate_telemetry(payload: dict[str, Any]) -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(payload)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Emit sample host-telemetry/1 report.")
    parser.add_argument("--report", default="target/reports/stage21-7-telemetry-sample.json")
    args = parser.parse_args(argv)
    sample_events = [
        {"sha256": "a" * 64, "family_id": "f1", "revision_id": "r1", "bytes": 100000},
        {"sha256": "a" * 64, "family_id": "f1", "revision_id": "r1", "bytes": 100000},
        {"sha256": "b" * 64, "family_id": "f1", "revision_id": "r2", "bytes": 105000},
        {"sha256": "c" * 64, "family_id": "f2", "revision_id": "r1", "bytes": 200000},
        {"sha256": "d" * 64, "family_id": "f3", "revision_id": "r1", "bytes": 150000},
    ]
    payload = compute_host_telemetry(
        sample_events,
        window_start="2026-12-01T00:00:00Z",
        window_end="2026-12-25T00:00:00Z",
        stored_bytes=390000,
        economics={
            "fixed_cost_usd8": 500_000_000,
            "var_new_usd8": 10_000_000,
            "var_repeat_usd8": 1_000_000,
            "baseline_doc_cost_usd8": 12_000_000,
            "total_spend_usd8": 38_000_000,
            "accepted_docs": 5,
        },
    )
    out = ROOT / args.report
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
