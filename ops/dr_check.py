"""DR integrity checklist and standalone cold-recovery runner for unidock Docker Compose.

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
import secrets
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from ops.volumes import ROOT, compose_cmd, fresh, restore


def _compose(
    project: str,
    *args: str,
    overlays: Sequence[Path | str] = (),
    env_file: Path | str | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = compose_cmd(project, *args, overlays=overlays, env_file=env_file)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)  # noqa: S603


def _call_compose(
    project: str,
    *args: str,
    overlays: Sequence[Path | str] = (),
    env_file: Path | str | None = None,
) -> subprocess.CompletedProcess[str]:
    if overlays or env_file is not None:
        return _compose(project, *args, overlays=overlays, env_file=env_file)
    return _compose(project, *args)


def _psql(
    project: str,
    sql: str,
    *,
    overlays: Sequence[Path | str] = (),
    env_file: Path | str | None = None,
) -> str:
    p = _call_compose(
        project,
        "exec",
        "-T",
        "db",
        "psql",
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        "fs",
        "-c",
        sql,
        overlays=overlays,
        env_file=env_file,
    )
    if p.returncode != 0:
        raise RuntimeError(f"psql failed: {p.stderr.strip()}")
    return p.stdout.strip()


def _parse_json_reply(res: subprocess.CompletedProcess[str]) -> tuple[bool, dict]:
    if res.returncode != 0:
        return False, {"error": res.stderr.strip()}
    try:
        return True, json.loads(res.stdout)
    except json.JSONDecodeError:
        return False, {"error": "invalid_json", "raw": res.stdout[:200]}


def _run_sql(
    project: str,
    sql: str,
    *,
    overlays: Sequence[Path | str] = (),
    env_file: Path | str | None = None,
) -> str:
    # Omit optional kwargs when empty so existing 2-arg unit-test mocks stay compatible.
    if overlays or env_file is not None:
        return _psql(project, sql, overlays=overlays, env_file=env_file)
    return _psql(project, sql)


def run_dr_check(
    project: str,
    *,
    report_path: Path | None = None,
    overlays: Sequence[Path | str] = (),
    env_file: Path | str | None = None,
) -> dict:
    data_checksums = _run_sql(project, "SHOW data_checksums", overlays=overlays, env_file=env_file)
    failures_raw = _run_sql(
        project,
        "SELECT coalesce(sum(checksum_failures), 0)::bigint FROM pg_stat_database",
        overlays=overlays,
        env_file=env_file,
    )
    checksum_failures = int(failures_raw)

    _run_sql(project, "CREATE EXTENSION IF NOT EXISTS amcheck", overlays=overlays, env_file=env_file)
    amcheck_bin = _call_compose(
        project,
        "exec",
        "-T",
        "db",
        "sh",
        "-c",
        "command -v pg_amcheck || true",
        overlays=overlays,
        env_file=env_file,
    )
    if amcheck_bin.stdout.strip():
        am_res = _call_compose(
            project,
            "exec",
            "-T",
            "db",
            "pg_amcheck",
            "--heapallindexed",
            "-U",
            "postgres",
            "-d",
            "fs",
            overlays=overlays,
            env_file=env_file,
        )
        amcheck_ok = am_res.returncode == 0
        amcheck_detail = (am_res.stdout + am_res.stderr).strip()
    else:
        _run_sql(
            project,
            "SELECT bt_index_check(indexrelid, true) FROM pg_index "
            "JOIN pg_class c ON c.oid = pg_index.indexrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "JOIN pg_am a ON a.oid = c.relam "
            "WHERE n.nspname = 'fs' AND a.amname = 'btree' AND pg_index.indisvalid",
            overlays=overlays,
            env_file=env_file,
        )
        amcheck_ok = True
        amcheck_detail = "sql_bt_index_check_ok"

    vs = _call_compose(project, "exec", "-T", "app", "/unidock", "verify-store", overlays=overlays, env_file=env_file)
    verify_store_ok = vs.returncode == 0 and vs.stdout.strip() == "true"

    ready_ok, ready_payload = _parse_json_reply(
        _call_compose(project, "exec", "-T", "app", "/unidock", "ready", overlays=overlays, env_file=env_file)
    )
    metrics_ok, metrics_payload = _parse_json_reply(
        _call_compose(project, "exec", "-T", "app", "/unidock", "metrics", overlays=overlays, env_file=env_file)
    )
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


def run_cold_recovery_dr_check(
    backup_dir: Path,
    *,
    project: str | None = None,
    report_path: Path | None = None,
    overlays: Sequence[Path | str] = (),
    env_file: Path | str | None = None,
    witness_file: Path | None = None,
    keep_project: bool = False,
) -> dict:
    """Restore a backup standalone (no live source project) and run full DR checks."""
    target = project or ("fscold" + secrets.token_hex(4))
    try:
        restore(
            target,
            backup_dir,
            overlays=overlays,
            env_file=env_file,
            standalone=True,
            witness_file=witness_file,
        )
        report = run_dr_check(target, report_path=report_path, overlays=overlays, env_file=env_file)
        report["mode"] = "cold_standalone_restore"
        report["backup_dir"] = str(backup_dir)
        if report_path is not None:
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return report
    finally:
        if not keep_project:
            _call_compose(target, "down", "-v", overlays=overlays, env_file=env_file)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run unidock PostgreSQL 19 DR checklist.")
    parser.add_argument("--project", default=None, help="Existing compose project; omit for disposable check.")
    parser.add_argument("--report", default="target/reports/dr.json")
    parser.add_argument("--overlay", action="append", default=[], type=Path, help="Compose overlay file (repeatable).")
    parser.add_argument("--env-file", default=None, type=Path, help="Compose env file.")
    parser.add_argument(
        "--cold-restore", default=None, type=Path, help="Backup directory for standalone cold DR restore."
    )
    parser.add_argument("--witness-file", default=None, type=Path, help="Out-of-band witness JSON for cold restore.")
    parser.add_argument(
        "--keep-project", action="store_true", help="Keep restored project running after --cold-restore."
    )
    args = parser.parse_args(argv)

    report_path = ROOT / args.report
    if args.cold_restore is not None:
        report = run_cold_recovery_dr_check(
            args.cold_restore,
            project=args.project,
            report_path=report_path,
            overlays=args.overlay,
            env_file=args.env_file,
            witness_file=args.witness_file,
            keep_project=args.keep_project,
        )
        print(json.dumps({"ok": report["ok"], "project": report["project"], "mode": report["mode"]}))
        return 0 if report["ok"] else 1

    disposable = args.project is None
    project = args.project or ("fsdr" + secrets.token_hex(4))
    env_backup = os.environ.copy()
    try:
        if disposable:
            fresh(project, overlays=args.overlay, env_file=args.env_file)
            os.environ["FS_PROJECT"] = project
            os.environ["FS_ALLOWED_PATHS"] = json.dumps(
                json.loads((ROOT / "deploy/demo-paths.json").read_text(encoding="utf-8"))
            )
            up = _call_compose(project, "up", "-d", "--wait", overlays=args.overlay, env_file=args.env_file)
            if up.returncode != 0:
                raise RuntimeError(f"compose up failed: {up.stderr.strip()}")
        report = run_dr_check(project, report_path=report_path, overlays=args.overlay, env_file=args.env_file)
        print(
            json.dumps(
                {
                    "ok": report["ok"],
                    "project": project,
                    "checksum_failures": report["checksum_failures"],
                    "amcheck_ok": report["amcheck_ok"],
                    "verify_store_ok": report["verify_store_ok"],
                    "metrics_schema": report["metrics"].get("schema"),
                }
            )
        )
        return 0 if report["ok"] else 1
    finally:
        if disposable:
            _call_compose(project, "down", "-v", overlays=args.overlay, env_file=args.env_file)
        os.environ.clear()
        os.environ.update(env_backup)


if __name__ == "__main__":
    sys.exit(main())
