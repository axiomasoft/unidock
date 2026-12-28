"""Offline supply-chain, license, and 152-FZ compliance auditor."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from tools.security.audit_checks import (
    CLIENT_FORBIDDEN_DB_DEPS,
    FORBIDDEN_COPYLEFT_LICENSES,
    PINNED_KEY_CRATES,
    PINNED_SECURITY_ADVISORIES,
    POPPLER_FORBIDDEN_TOKENS,
    TARGET_LIBARCHIVE_CVES,
    _audit_client_workspace,
    _audit_no_gpl_poppler,
    _audit_system_libarchive,
    _check_offline_advisories,
    _check_pinned_security,
    _iter_poppler_scan_paths,
    _parse_advisory_md,
    _parse_cargo_lock,
    _partition_active_advisories,
    _resolve_crates_dir,
    audit_deny_toml,
    audit_lockfile,
)
from tools.security.semver import (
    is_version_vulnerable as _is_version_vulnerable,
)
from tools.security.semver import (
    match_atom as _match_atom,
)
from tools.security.semver import (
    matches_any_req as _matches_any_req,
)

ROOT = Path(__file__).resolve().parents[2]


def _active_cargo_packages() -> dict[str, set[str]] | None:
    """Return packages actually reachable in the workspace graph with --all-features."""
    cargo = shutil.which("cargo")
    if not cargo:
        return None
    try:
        res = subprocess.run(  # noqa: S603
            [
                cargo,
                "tree",
                "--locked",
                "--offline",
                "--workspace",
                "--all-features",
                "--prefix",
                "none",
                "--format",
                "{p}",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    pkgs: dict[str, set[str]] = {}
    for line in res.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2:
            pkgs.setdefault(parts[0], set()).add(parts[1].lstrip("v"))
    return pkgs


def _probe_external_tools() -> dict[str, str]:
    tools: dict[str, str] = {}
    for tool in ("cargo-audit", "cargo-deny"):
        found = shutil.which(tool)
        if not found:
            tools[tool] = "not_installed_offline_fallback"
            continue
        try:
            res = subprocess.run([found, "--version"], cwd=ROOT, capture_output=True, text=True, timeout=10)  # noqa: S603
            tools[tool] = res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else "available"
        except (OSError, subprocess.SubprocessError):
            tools[tool] = "available"
    return tools


def run_audit(
    report_path: Path | None = None,
    *,
    require_advisory_db: bool = True,
    require_active_graph: bool = True,
    advisory_db_root: Path | None = None,
) -> dict:
    cargo_pkgs = _parse_cargo_lock(ROOT / "Cargo.lock")
    active_pkgs = _active_cargo_packages()
    lock_ok, lock_errors = audit_lockfile(ROOT / "lockfile.toml")
    deny_ok, deny_errors = audit_deny_toml(ROOT / "deny.toml")
    poppler_info = _audit_no_gpl_poppler(ROOT)
    env_db = os.environ.get("UNIDOCK_ADVISORY_DB")
    db_root = advisory_db_root or (Path(env_db) if env_db else Path.home() / ".cargo/advisory-dbs")
    adv_scanned, all_vuln_advs, informational_advs, adv_checked = _check_offline_advisories(cargo_pkgs, db_root)
    pinned_checks = _check_pinned_security(cargo_pkgs, db_root)
    libarchive_info = _audit_system_libarchive()
    client_audit = _audit_client_workspace(ROOT, db_root)
    active_vuln_advs, inactive_vuln_advs = _partition_active_advisories(all_vuln_advs, active_pkgs)
    external_tools = _probe_external_tools()

    db_ok = adv_scanned or not require_advisory_db
    graph_ok = (active_pkgs is not None) or not require_active_graph
    ok = (
        lock_ok
        and deny_ok
        and bool(client_audit["ok"])
        and poppler_info["poppler_gpl_free"]
        and len(active_vuln_advs) == 0
        and db_ok
        and graph_ok
    )
    report = {
        "schema": "supply-chain-audit/1",
        "ok": ok,
        "strict_mode": require_advisory_db and require_active_graph,
        "cargo_packages": len(cargo_pkgs),
        "active_cargo_packages": len(active_pkgs) if active_pkgs is not None else None,
        "deny_toml_ok": deny_ok,
        "deny_errors": deny_errors,
        "lockfile_ok": lock_ok,
        "lockfile_errors": lock_errors,
        "poppler_gpl_free": poppler_info["poppler_gpl_free"],
        "poppler_violations": poppler_info["poppler_violations"],
        "advisory_db_scanned": adv_scanned,
        "advisories_checked": adv_checked,
        "vulnerable_advisories_count": len(active_vuln_advs),
        "vulnerable_advisories": active_vuln_advs,
        "inactive_lockfile_advisories_count": len(inactive_vuln_advs),
        "inactive_lockfile_advisories": inactive_vuln_advs,
        "informational_advisories_count": len(informational_advs),
        "informational_advisories": informational_advs,
        "pinned_security_checks": pinned_checks,
        "client_audit": client_audit,
        "system_libarchive": libarchive_info,
        "external_tools": external_tools,
    }
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run supply-chain, license, and 152-FZ audit.")
    parser.add_argument("--report", default="target/reports/supply-chain.json")
    parser.add_argument(
        "--advisory-db",
        default=None,
        help="Optional path to RustSec advisory-db directory or parent advisory-dbs root.",
    )
    parser.add_argument(
        "--allow-missing-db",
        action="store_true",
        help="Allow passing offline when RustSec advisory-db or cargo graph is unavailable.",
    )
    args = parser.parse_args(argv)
    db_path = Path(args.advisory_db) if args.advisory_db else None
    report = run_audit(
        ROOT / args.report,
        require_advisory_db=not args.allow_missing_db,
        require_active_graph=not args.allow_missing_db,
        advisory_db_root=db_path,
    )
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 1


__all__ = [
    "CLIENT_FORBIDDEN_DB_DEPS",
    "FORBIDDEN_COPYLEFT_LICENSES",
    "PINNED_KEY_CRATES",
    "PINNED_SECURITY_ADVISORIES",
    "POPPLER_FORBIDDEN_TOKENS",
    "ROOT",
    "TARGET_LIBARCHIVE_CVES",
    "_audit_client_workspace",
    "_audit_no_gpl_poppler",
    "_audit_system_libarchive",
    "_check_offline_advisories",
    "_check_pinned_security",
    "_is_version_vulnerable",
    "_iter_poppler_scan_paths",
    "_match_atom",
    "_matches_any_req",
    "_parse_advisory_md",
    "_parse_cargo_lock",
    "_partition_active_advisories",
    "_resolve_crates_dir",
    "audit_deny_toml",
    "audit_lockfile",
    "main",
    "run_audit",
]

if __name__ == "__main__":
    sys.exit(main())
