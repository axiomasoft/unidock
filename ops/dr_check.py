"""DR integrity checklist for a running unidock Docker Compose project.

Checks:
  - pg_stat_database.checksum_failures == 0 (explicitly records data_checksums setting)
  - pg_amcheck --heapallindexed -d fs (0 heap/B-tree corruptions)
  - /unidock verify-store
  - /unidock ready
  - /unidock metrics (observability/1)
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

from ops.volumes import ROOT, fresh


def _compose(project: str, *args: str) -> subprocess.CompletedProcess[str]:
    cmd = ["docker", "compose", "-p", project, "-f", str(ROOT / "deploy/compose.yaml"), *args]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)


def _psql(project: str, sql: str) -> str:
    p = _compose(project, "exec", "-T", "db", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "fs", "-c", sql)
    if p.returncode != 0:
        raise RuntimeError(f"psql failed: {p.stderr.strip()}")
    return p.stdout.strip()


def run_dr_check(project: str, *, report_path: Path | None = None) -> dict:
    data_checksums = _psql(project, "SHOW data_checksums")
    checksum_failures_raw = _psql(project, "SELECT coalesce(sum(checksum_failures), 0)::bigint FROM pg_stat_database")
    checksum_failures = int(checksum_failures_raw)

    # Check amcheck availability and run pg_amcheck --heapallindexed when present.
    _psql(project, "CREATE EXTENSION IF NOT EXISTS amcheck")
    amcheck_bin = _compose(project, "exec", "-T", "db", "sh", "-c", "command -v pg_amcheck || true")
    amcheck_path = amcheck_bin.stdout.strip()
    if amcheck_path:
        am_res = _compose(project, "exec", "-T", "db", "pg_amcheck", "--heapallindexed", "-U", "postgres", "-d", "fs")
        amcheck_ok = am_res.returncode == 0
        amcheck_detail = (am_res.stdout + am_res.stderr).strip()
    else:
        # Fallback to direct bt_index_check via SQL if CLI wrapper is absent.
        _psql(
            project,
            "SELECT bt_index_check(indexrelid, true) FROM pg_index "
            "JOIN pg_class c ON c.oid = pg_index.indexrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "JOIN pg_am a ON a.oid = c.relam "
            "WHERE n.nspname = 'fs' AND a.amname = 'btree' AND pg_index.indisvalid",
        )
        amcheck_ok = True
        amcheck_detail = "sql_bt_index_check_ok"

    vs = _compose(project, "exec", "-T", "app", "/unidock", "verify-store")
    verify_store_ok = vs.returncode == 0 and vs.stdout.strip() == "true"

    rd = _compose(project, "exec", "-T", "app", "/unidock", "ready")
    ready_ok = rd.returncode == 0
    if ready_ok:
        try:
            ready_payload = json.loads(rd.stdout)
        except json.JSONDecodeError:
            ready_ok = False
            ready_payload = {"error": "invalid_json", "raw": rd.stdout[:200]}
    else:
        ready_payload = {"error": rd.stderr.strip()}

    mt = _compose(project, "exec", "-T", "app", "/unidock", "metrics")
    metrics_ok = mt.returncode == 0
    if metrics_ok:
        try:
            metrics_payload = json.loads(mt.stdout)
        except json.JSONDecodeError:
            metrics_ok = False
            metrics_payload = {"error": "invalid_json", "raw": mt.stdout[:200]}
    else:
        metrics_payload = {"error": mt.stderr.strip()}

    overall_ok = (
        checksum_failures == 0
        and amcheck_ok
        and verify_store_ok
        and ready_ok
        and metrics_ok
        and metrics_payload.get("schema") == "observability/1"
    )
    report = {
        "schema": "dr-check/1",
        "project": project,
        "ok": overall_ok,
        "data_checksums": data_checksums,
        "checksum_failures": checksum_failures,
        "amcheck_ok": amcheck_ok,
        "amcheck_detail": amcheck_detail[:500],
        "verify_store_ok": verify_store_ok,
        "ready": ready_payload,
        "metrics": metrics_payload,
    }
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run unidock PostgreSQL 19 DR checklist.")
    parser.add_argument("--project", default=None, help="Existing compose project; omit for disposable check.")
    parser.add_argument("--report", default="target/reports/dr.json")
    args = parser.parse_args(argv)

    disposable = args.project is None
    project = args.project or ("fsdr" + secrets.token_hex(4))
    env_backup = os.environ.copy()
    try:
        if disposable:
            fresh(project)
            os.environ["FS_PROJECT"] = project
            os.environ["FS_ALLOWED_PATHS"] = json.dumps(
                json.loads((ROOT / "deploy/demo-paths.json").read_text(encoding="utf-8"))
            )
            up = _compose(project, "up", "-d", "--wait")
            if up.returncode != 0:
                raise RuntimeError(f"compose up failed: {up.stderr.strip()}")
        report = run_dr_check(project, report_path=ROOT / args.report)
        print(json.dumps({"ok": report["ok"], "project": project, "checksum_failures": report["checksum_failures"], "amcheck_ok": report["amcheck_ok"], "verify_store_ok": report["verify_store_ok"], "metrics_schema": report["metrics"].get("schema")}))
        return 0 if report["ok"] else 1
    finally:
        if disposable:
            _compose(project, "down", "-v")
        os.environ.clear()
        os.environ.update(env_backup)


if __name__ == "__main__":
    sys.exit(main())
