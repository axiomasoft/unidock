"""Verify formal specification synchronization with PG 19 migrations and required properties."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
REQUIRED_INVARIANTS = (
    "NoDoubleExternalCharge",
    "NoReadAfterRevokeEpoch",
    "NoSilentHeadSwap",
    "NoEventLossBeforeAck",
    "NoLeakageOnPartialInfluence",
    "HoldAlwaysBlocksDelete",
    "FenceMonotonicity",
)
REQUIRED_LIVENESS = (
    "EventualReapPreArm",
    "EventualEventDelivery",
)


def check_spec_sync(root: Path = ROOT) -> dict:
    errors: list[str] = []
    qnt_path = root / "specs/core_safety.qnt"
    cfg_path = root / "specs/core_safety.cfg"
    itf_path = root / "specs/itf/core_safety_traces.json"
    sums_path = root / "migrations/pg19/SHA256SUMS"

    for p in (qnt_path, cfg_path, itf_path, sums_path):
        if not p.is_file():
            errors.append(f"missing required file: {p.relative_to(root)}")

    if errors:
        return {"ok": False, "errors": errors}

    qnt = qnt_path.read_text(encoding="utf-8")
    cfg = cfg_path.read_text(encoding="utf-8")
    migrations = [ln for ln in sums_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    migration_count = len(migrations)

    match = re.search(r"(?:pure\s+val|val|const)\s+SPEC_MIGRATION_VERSION\s*:\s*int\s*=\s*(\d+)", qnt)
    spec_version = int(match.group(1)) if match else None
    if spec_version is None:
        errors.append("missing SPEC_MIGRATION_VERSION in specs/core_safety.qnt")
    elif spec_version != migration_count:
        errors.append(
            f"SPEC_MIGRATION_VERSION ({spec_version}) != migrations/pg19 count ({migration_count})"
        )

    for inv in REQUIRED_INVARIANTS:
        if f"val {inv}" not in qnt:
            errors.append(f"invariant missing from core_safety.qnt: {inv}")
        if f"INVARIANT {inv}" not in cfg:
            errors.append(f"invariant missing from core_safety.cfg: {inv}")

    for prop in REQUIRED_LIVENESS:
        if f"temporal {prop}" not in qnt:
            errors.append(f"liveness property missing from core_safety.qnt: {prop}")
        if f"PROPERTY {prop}" not in cfg:
            errors.append(f"liveness property missing from core_safety.cfg: {prop}")

    try:
        itf = json.loads(itf_path.read_text(encoding="utf-8"))
        traces = itf.get("traces", [])
        if not isinstance(traces, list) or not traces:
            errors.append("specs/itf/core_safety_traces.json has no traces")
        if itf.get("migration_version") != migration_count:
            errors.append(
                f"ITF migration_version ({itf.get('migration_version')}) != {migration_count}"
            )
    except json.JSONDecodeError as exc:
        errors.append(f"invalid ITF JSON: {exc}")

    return {
        "ok": not errors,
        "migration_count": migration_count,
        "spec_migration_version": spec_version,
        "invariants": len(REQUIRED_INVARIANTS),
        "liveness_properties": len(REQUIRED_LIVENESS),
        "errors": errors,
    }


def main() -> int:
    result = check_spec_sync()
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
