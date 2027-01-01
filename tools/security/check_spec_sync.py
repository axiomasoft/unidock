"""Verify formal specification synchronization with PG 19 migrations and required properties."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REQUIRED_INVARIANTS = (
    "NoDoubleExternalCharge",
    "NoReadAfterRevokeEpoch",
    "NoSilentHeadSwap",
    "NoEventLossBeforeAck",
    "NoLeakageOnPartialInfluence",
    "HoldAlwaysBlocksDelete",
    "FenceMonotonicity",
    "PrunedNeverHeadOrUnacked",
)
REQUIRED_LIVENESS = (
    "EventualReapPreArm",
    "EventualEventDelivery",
    "EventualDocumentTermination",
)
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_MIGRATION_FILE_RE = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")


def _strip_quint_comments(text: str) -> str:
    without_block = _BLOCK_COMMENT_RE.sub("", text)
    return _LINE_COMMENT_RE.sub("", without_block)


def _check_migrations_sequence(lines: list[str]) -> list[str]:
    errors: list[str] = []
    numbers: list[int] = []
    for line in lines:
        parts = line.split("  ", 1)
        if len(parts) != 2:
            errors.append(f"malformed migrations/pg19/SHA256SUMS line: {line}")
            continue
        match = _MIGRATION_FILE_RE.match(parts[1].strip())
        if not match:
            errors.append(f"invalid migration filename in SHA256SUMS: {parts[1]}")
            continue
        numbers.append(int(match.group(1)))
    expected = list(range(1, len(lines) + 1))
    if numbers != expected:
        errors.append(f"migrations/pg19/SHA256SUMS numbering not sequential 001..{len(lines):03d}: {numbers}")
    return errors


def _extract_quint_body(qnt_clean: str, keyword: str, name: str) -> str | None:
    pattern = re.compile(
        rf"\b{re.escape(keyword)}\s+{re.escape(name)}(?:\([^)]*\))?(?:\s*:\s*[^=]+)?\s*=\s*(.*?)(?=\n\s*(?:val|pure\s+val|temporal|action|run|def|var|const|type|\}})|\Z)",
        re.S,
    )
    match = pattern.search(qnt_clean)
    return match.group(1).strip() if match else None


def _is_trivial_true(body: str) -> bool:
    collapsed = re.sub(r"[\s()]+", "", body).casefold()
    return re.fullmatch(r"(?:always|eventually)*true", collapsed) is not None


def _check_itf_traces(itf_path: Path, migration_count: int) -> list[str]:
    errors: list[str] = []
    try:
        itf = json.loads(itf_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"invalid ITF JSON: {exc}"]
    traces = itf.get("traces", [])
    if not isinstance(traces, list) or not traces:
        errors.append("specs/itf/core_safety_traces.json has no traces")
    if itf.get("migration_version") != migration_count:
        errors.append(f"ITF migration_version ({itf.get('migration_version')}) != {migration_count}")
    if isinstance(traces, list):
        for idx, trace in enumerate(traces):
            if not isinstance(trace, dict) or not isinstance(trace.get("name"), str) or not trace["name"].strip():
                errors.append(f"ITF trace[{idx}] missing non-empty name")
                continue
            states = trace.get("states")
            if not isinstance(states, list) or len(states) < 2:
                errors.append(f"ITF trace {trace['name']!r} must have at least 2 states")
                continue
            if not isinstance(states[0], dict) or states[0].get("action") != "init":
                errors.append(f"ITF trace {trace['name']!r} must start with action 'init'")
            for sidx, state in enumerate(states):
                if (
                    not isinstance(state, dict)
                    or not isinstance(state.get("action"), str)
                    or not state["action"].strip()
                ):
                    errors.append(f"ITF trace {trace['name']!r} state[{sidx}] missing action transition")
    return errors


def _check_fault_profiles(fault_path: Path) -> list[str]:
    if not fault_path.is_file():
        return ["missing required file: specs/fault_profiles.json"]
    try:
        data = json.loads(fault_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"invalid specs/fault_profiles.json: {exc}"]
    errors: list[str] = []
    if data.get("schema") != "fault-profiles/1":
        errors.append(f"specs/fault_profiles.json schema mismatch: {data.get('schema')!r}")
    if not isinstance(data.get("release_gate_profiles"), dict) or not data["release_gate_profiles"]:
        errors.append("specs/fault_profiles.json missing release_gate_profiles")
    if not isinstance(data.get("wire_v3_proxy"), dict) or not data["wire_v3_proxy"]:
        errors.append("specs/fault_profiles.json missing wire_v3_proxy")
    return errors


def check_spec_sync(root: Path = ROOT) -> dict:
    errors: list[str] = []
    qnt_path = root / "specs/core_safety.qnt"
    cfg_path = root / "specs/core_safety.cfg"
    itf_path = root / "specs/itf/core_safety_traces.json"
    fault_path = root / "specs/fault_profiles.json"
    sums_path = root / "migrations/pg19/SHA256SUMS"

    for p in (qnt_path, cfg_path, itf_path, fault_path, sums_path):
        if not p.is_file():
            errors.append(f"missing required file: {p.relative_to(root)}")
    if errors:
        return {"ok": False, "errors": errors}

    qnt_clean = _strip_quint_comments(qnt_path.read_text(encoding="utf-8"))
    cfg = {line.strip() for line in cfg_path.read_text(encoding="utf-8").splitlines()}
    migrations = [ln for ln in sums_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    migration_count = len(migrations)
    errors.extend(_check_migrations_sequence(migrations))

    match = re.search(r"(?:pure\s+val|val|const)\s+SPEC_MIGRATION_VERSION\s*:\s*int\s*=\s*(\d+)", qnt_clean)
    spec_version = int(match.group(1)) if match else None
    if spec_version is None:
        errors.append("missing SPEC_MIGRATION_VERSION in specs/core_safety.qnt")
    elif spec_version != migration_count:
        errors.append(f"SPEC_MIGRATION_VERSION ({spec_version}) != migrations/pg19 count ({migration_count})")

    claim = _extract_quint_body(qnt_clean, "action", "Claim")
    if not claim or not re.search(r"\banalysisEpoch\.get\(j\)\s*==\s*epoch\b", claim):
        errors.append("Claim missing job epoch guard in core_safety.qnt")

    for inv in REQUIRED_INVARIANTS:
        body = _extract_quint_body(qnt_clean, "val", inv)
        if body is None:
            errors.append(f"invariant missing from core_safety.qnt: {inv}")
        elif _is_trivial_true(body):
            errors.append(f"invariant is trivially true in core_safety.qnt: {inv}")
        if f"INVARIANT {inv}" not in cfg:
            errors.append(f"invariant missing from core_safety.cfg: {inv}")

    for prop in REQUIRED_LIVENESS:
        body = _extract_quint_body(qnt_clean, "temporal", prop)
        if body is None:
            errors.append(f"liveness property missing from core_safety.qnt: {prop}")
        elif _is_trivial_true(body):
            errors.append(f"liveness property is trivially true in core_safety.qnt: {prop}")
        if f"PROPERTY {prop}" not in cfg:
            errors.append(f"liveness property missing from core_safety.cfg: {prop}")

    errors.extend(_check_itf_traces(itf_path, migration_count))
    errors.extend(_check_fault_profiles(fault_path))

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
