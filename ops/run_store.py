"""External TTL-managed diagnostic run store outside PostgreSQL 19.

Layout: `<root>/YYYY-MM-DD/<doc_id>/<run_id>/`.
Clean runs store only a compact `summary.json` (<= 4 KiB, typically 1-2 KiB)
when `pass_clean_mode == "summary_only"`; fail/gap/disputed runs retain full
diagnostic bundles until BOTH TTL has elapsed and the run is `gold_verified`
(and not pinned).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ops.run_compare import SCHEMA, RunMetrics, RunRecord, compare_runs, select_best_run
from ops.scratch import Scratch

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VALID_OUTCOMES = frozenset({"clean", "fail", "gap", "disputed"})
_PROTECTED_OUTCOMES = frozenset({"fail", "gap", "disputed"})

CLEAN_MODE_SUMMARY = "summary_only"
CLEAN_MODE_FULL = "full"

__all__ = [
    "CLEAN_MODE_FULL",
    "CLEAN_MODE_SUMMARY",
    "SCHEMA",
    "DiagnosticRunStore",
    "RunMetrics",
    "RunRecord",
    "RunRetentionPolicy",
    "compare_runs",
    "select_best_run",
]


@dataclass(frozen=True)
class RunRetentionPolicy:
    """Fail-closed retention policy for external diagnostic run artifacts."""

    pass_clean_mode: str = CLEAN_MODE_SUMMARY
    fail_or_gap_ttl_days: int = 30
    clean_ttl_days: int = 14
    max_total_bytes: int = 512 * 1024 * 1024
    max_summary_bytes: int = 4096
    allow_symlinks: bool = False

    def __post_init__(self) -> None:
        if self.pass_clean_mode not in (CLEAN_MODE_SUMMARY, CLEAN_MODE_FULL):
            raise ValueError(f"invalid_pass_clean_mode:{self.pass_clean_mode}")
        if self.fail_or_gap_ttl_days < 0 or self.clean_ttl_days < 0:
            raise ValueError("negative_ttl_days")
        if self.max_total_bytes <= 0 or self.max_summary_bytes < 512:
            raise ValueError("invalid_quota_bytes")


def _validate_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value) or ".." in value:
        raise ValueError(f"invalid_{label}:{value!r}")
    return value


def _validate_date_bucket(value: str) -> str:
    if not _DATE_RE.fullmatch(value):
        raise ValueError(f"invalid_date_bucket:{value!r}")
    return value


def _validate_rel_artifact_path(rel: str) -> Path:
    if not rel or "\x00" in rel or "\\" in rel:
        raise ValueError(f"unsafe_artifact_path:{rel!r}")
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts or p.name in ("", ".", ".."):
        raise ValueError(f"unsafe_artifact_path:{rel!r}")
    if p.as_posix() == "summary.json":
        raise ValueError("artifact_cannot_override_summary")
    return p


def _ensure_no_symlink_in_chain(root: Path, target: Path, *, allow_symlinks: bool) -> None:
    if allow_symlinks:
        return
    if root.exists() and root.is_symlink():
        raise ValueError("run_store_root_symlink_forbidden")
    cur = target
    root_res = root.resolve()
    while True:
        if cur.exists() and cur.is_symlink():
            raise ValueError(f"symlink_forbidden:{cur.name}")
        if cur == root:
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    if not target.resolve().is_relative_to(root_res):
        raise ValueError("path_traversal_blocked")


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> int:
    raw = (json.dumps(dict(data), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return len(raw)


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for entry in path.rglob("*"):
        if entry.is_file() and not entry.is_symlink():
            total += entry.stat().st_size
    return total


def _parse_utc(ts: str) -> datetime:
    parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class DiagnosticRunStore:
    """TTL- and quota-managed external store for diagnostic run artifacts."""

    def __init__(self, root: Path | str, policy: RunRetentionPolicy | None = None) -> None:
        self.root = Path(root)
        self.policy = policy if policy is not None else RunRetentionPolicy()
        if not self.policy.allow_symlinks and self.root.exists() and self.root.is_symlink():
            raise ValueError("run_store_root_symlink_forbidden")

    def _run_dir(self, date_bucket: str, doc_id: str, run_id: str) -> Path:
        _validate_date_bucket(date_bucket)
        _validate_identifier(doc_id, "doc_id")
        _validate_identifier(run_id, "run_id")
        target = self.root / date_bucket / doc_id / run_id
        _ensure_no_symlink_in_chain(self.root, target, allow_symlinks=self.policy.allow_symlinks)
        return target

    def _write_staged_artifacts(
        self,
        stage_dir: Path,
        artifacts: Mapping[str, bytes],
    ) -> tuple[int, int]:
        count = 0
        payload_bytes = 0
        for rel, content in sorted(artifacts.items()):
            rel_path = _validate_rel_artifact_path(rel)
            dest = stage_dir / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            dest.write_bytes(content)
            os.chmod(dest, 0o600)
            count += 1
            payload_bytes += len(content)
        return count, payload_bytes

    def record_run(
        self,
        *,
        doc_id: str,
        run_id: str,
        outcome: str,
        metrics: RunMetrics | Mapping[str, Any] | None = None,
        engine_versions: Mapping[str, str] | None = None,
        source_sha: str = "",
        ref_status: str = "silver",
        pinned: bool = False,
        artifacts: Mapping[str, bytes] | None = None,
        created_at: datetime | None = None,
    ) -> RunRecord:
        """Persist a run bundle atomically under `policy` via `ops.scratch.Scratch`."""
        norm_outcome = str(outcome).strip().lower()
        if norm_outcome not in _VALID_OUTCOMES:
            raise ValueError(f"invalid_outcome:{norm_outcome}")
        ts = (created_at or datetime.now(UTC)).astimezone(UTC)
        date_bucket = ts.strftime("%Y-%m-%d")
        dest = self._run_dir(date_bucket, doc_id, run_id)
        if dest.exists():
            raise ValueError(f"run_already_exists:{doc_id}/{run_id}")
        run_metrics = metrics if isinstance(metrics, RunMetrics) else RunMetrics.from_mapping(metrics or {})
        keep_artifacts = bool(artifacts) and (
            norm_outcome in _PROTECTED_OUTCOMES or self.policy.pass_clean_mode == CLEAN_MODE_FULL
        )
        eff_source_sha: str = source_sha or hashlib.sha256(f"{doc_id}:{run_id}".encode()).hexdigest()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with Scratch() as tmp:
            stage = Path(tmp) / "run"
            stage.mkdir(mode=0o700)
            art_count, art_bytes = (
                self._write_staged_artifacts(stage, artifacts) if (keep_artifacts and artifacts) else (0, 0)
            )
            summary: dict[str, Any] = {
                "schema": SCHEMA,
                "doc_id": doc_id,
                "run_id": run_id,
                "date_bucket": date_bucket,
                "created_at": ts.isoformat(),
                "outcome": norm_outcome,
                "ref_status": str(ref_status),
                "pinned": bool(pinned),
                "source_sha": eff_source_sha,
                "engine_versions": {str(k): str(v) for k, v in sorted((engine_versions or {}).items())},
                "metrics": run_metrics.to_dict(),
                "artifact_count": art_count,
                "total_bytes": art_bytes,
            }
            summary_bytes = _atomic_write_json(stage / "summary.json", summary)
            if (
                norm_outcome == "clean"
                and self.policy.pass_clean_mode == CLEAN_MODE_SUMMARY
                and summary_bytes > self.policy.max_summary_bytes
            ):
                raise ValueError(f"clean_summary_too_large:{summary_bytes}")
            total_bytes: int = art_bytes + summary_bytes
            summary["total_bytes"] = total_bytes
            _atomic_write_json(stage / "summary.json", summary)
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.move(str(stage), str(dest))

        self._enforce_quota_only()
        return RunRecord(
            doc_id=doc_id,
            run_id=run_id,
            date_bucket=date_bucket,
            created_at=ts.isoformat(),
            outcome=norm_outcome,
            engine_versions={str(k): str(v) for k, v in sorted((engine_versions or {}).items())},
            source_sha=eff_source_sha,
            ref_status=str(ref_status),
            pinned=bool(pinned),
            metrics=run_metrics,
            artifact_count=art_count,
            total_bytes=total_bytes,
        )

    def _iter_entries(self) -> list[tuple[Path, dict[str, Any]]]:
        if not self.root.is_dir():
            return []
        entries: list[tuple[Path, dict[str, Any]]] = []
        for summary_path in sorted(self.root.glob("*/*/*/summary.json")):
            if summary_path.is_symlink() and not self.policy.allow_symlinks:
                raise ValueError(f"symlink_forbidden:{summary_path.name}")
            _ensure_no_symlink_in_chain(self.root, summary_path.parent, allow_symlinks=self.policy.allow_symlinks)
            data = json.loads(summary_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("schema") == SCHEMA:
                entries.append((summary_path.parent, data))
        return entries

    def _find_entry(self, doc_id: str, run_id: str) -> tuple[Path, dict[str, Any]]:
        _validate_identifier(doc_id, "doc_id")
        _validate_identifier(run_id, "run_id")
        for run_dir, data in self._iter_entries():
            if data.get("doc_id") == doc_id and data.get("run_id") == run_id:
                return run_dir, data
        raise FileNotFoundError(f"run_not_found:{doc_id}/{run_id}")

    def mark_gold_verified(self, doc_id: str, run_id: str) -> dict[str, Any]:
        run_dir, data = self._find_entry(doc_id, run_id)
        data["ref_status"] = "gold_verified"
        _atomic_write_json(run_dir / "summary.json", data)
        return data

    def set_pin(self, doc_id: str, run_id: str, pinned: bool) -> dict[str, Any]:
        run_dir, data = self._find_entry(doc_id, run_id)
        data["pinned"] = bool(pinned)
        _atomic_write_json(run_dir / "summary.json", data)
        return data

    def _enforce_quota_only(self) -> list[str]:
        entries = self._iter_entries()
        sizes = [(p, d, _dir_size_bytes(p)) for p, d in entries]
        total = sum(sz for _, _, sz in sizes)
        if total <= self.policy.max_total_bytes:
            return []
        evictable = sorted(
            (item for item in sizes if item[1].get("outcome") == "clean" and not item[1].get("pinned")),
            key=lambda item: _parse_utc(str(item[1]["created_at"])),
        )
        evicted: list[str] = []
        for path, data, sz in evictable:
            if total <= self.policy.max_total_bytes:
                break
            shutil.rmtree(path)
            total -= sz
            evicted.append(f"{data['doc_id']}/{data['run_id']}")
        if total > self.policy.max_total_bytes:
            raise ValueError(f"run_store_quota_exceeded:{total}>{self.policy.max_total_bytes}")
        return evicted

    def enforce_retention(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Evict expired unpinned clean runs and expired gold_verified fail/gap/disputed runs."""
        cur = (now or datetime.now(UTC)).astimezone(UTC)
        clean_cutoff = cur - timedelta(days=self.policy.clean_ttl_days)
        fail_cutoff = cur - timedelta(days=self.policy.fail_or_gap_ttl_days)
        evicted_ttl: list[str] = []
        for run_dir, data in self._iter_entries():
            if data.get("pinned"):
                continue
            created = _parse_utc(str(data["created_at"]))
            outcome = str(data.get("outcome") or "")
            is_expired_clean = outcome == "clean" and created < clean_cutoff
            is_expired_diag = (
                outcome in _PROTECTED_OUTCOMES and data.get("ref_status") == "gold_verified" and created < fail_cutoff
            )
            if is_expired_clean or is_expired_diag:
                shutil.rmtree(run_dir)
                evicted_ttl.append(f"{data['doc_id']}/{data['run_id']}")
        evicted_quota = self._enforce_quota_only()
        return {
            "schema": "run-retention-report/1",
            "evicted_ttl": evicted_ttl,
            "evicted_quota": evicted_quota,
            "stats": self.summary_stats(),
        }

    def list_runs(self, *, doc_id: str | None = None) -> list[dict[str, Any]]:
        if doc_id is not None:
            _validate_identifier(doc_id, "doc_id")
        return [d for _, d in self._iter_entries() if doc_id is None or d.get("doc_id") == doc_id]

    def summary_stats(self) -> dict[str, Any]:
        """Read-only telemetry summary safe when root directory does not yet exist."""
        entries = self._iter_entries()
        clean_count = diag_count = pinned_count = total_bytes = 0
        for run_dir, data in entries:
            total_bytes += _dir_size_bytes(run_dir)
            if data.get("outcome") == "clean":
                clean_count += 1
            else:
                diag_count += 1
            if data.get("pinned"):
                pinned_count += 1
        return {
            "available": self.root.is_dir(),
            "total_runs": len(entries),
            "clean_runs": clean_count,
            "diagnostic_runs": diag_count,
            "pinned_runs": pinned_count,
            "total_bytes": total_bytes,
            "max_total_bytes": self.policy.max_total_bytes,
            "pass_clean_mode": self.policy.pass_clean_mode,
            "fail_or_gap_ttl_days": self.policy.fail_or_gap_ttl_days,
        }
