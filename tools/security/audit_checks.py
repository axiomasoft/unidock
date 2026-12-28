"""Offline check helpers for `tools.security.audit`."""

from __future__ import annotations

import gzip
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

from tools.security.semver import is_version_vulnerable as _is_version_vulnerable

PINNED_KEY_CRATES = (
    "lopdf",
    "hayro-syntax",
    "hayro",
    "zstd",
    "zstd-safe",
    "serde_json",
    "seccompiler",
    "memmap2",
    "zip",
)
PINNED_SECURITY_ADVISORIES = (
    ("RUSTSEC-2026-0187", "lopdf"),
    ("RUSTSEC-2026-0403", "zstd-safe"),
    ("RUSTSEC-2026-0649", "serde_json"),
    ("RUSTSEC-2026-0650", "serde_json"),
    ("RUSTSEC-2026-0659", "serde_json"),
)
TARGET_LIBARCHIVE_CVES = ("CVE-2026-16517", "CVE-2026-124851")
FORBIDDEN_COPYLEFT_LICENSES = (
    "GPL-2.0",
    "GPL-2.0-only",
    "GPL-2.0-or-later",
    "GPL-3.0",
    "GPL-3.0-only",
    "GPL-3.0-or-later",
    "AGPL-3.0",
    "AGPL-3.0-only",
    "AGPL-3.0-or-later",
    "SSPL-1.0",
    "BSL-1.0",
)
CLIENT_FORBIDDEN_DB_DEPS = ("sqlx", "postgres", "tokio-postgres", "unidock-pg")
POPPLER_FORBIDDEN_TOKENS = ("pdftoppm", "pdfinfo", "libpoppler", "/usr/share/poppler")


def _parse_cargo_lock(path: Path) -> dict[str, set[str]]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    pkgs: dict[str, set[str]] = {}
    for pkg in data.get("package", ()):
        name = pkg.get("name", "")
        ver = pkg.get("version", "")
        if name and ver:
            pkgs.setdefault(name, set()).add(ver)
    return pkgs


def _resolve_crates_dir(db_root: Path) -> Path | None:
    if not db_root.is_dir():
        return None
    if (db_root / "crates").is_dir():
        return db_root / "crates"
    dbs = sorted(p for p in db_root.iterdir() if (p / "crates").is_dir())
    return dbs[0] / "crates" if dbs else None


def _parse_advisory_md(md: Path) -> dict | None:
    text = md.read_text(encoding="utf-8", errors="replace")
    if not text.startswith("```toml"):
        return None
    parts = text.split("```", 2)
    if len(parts) < 3:
        return None
    try:
        return tomllib.loads(parts[1].removeprefix("toml").strip())
    except Exception:
        return None


def _check_offline_advisories(
    cargo_pkgs: dict[str, set[str]], db_root: Path
) -> tuple[bool, list[dict], list[dict], int]:
    """Scan Cargo.lock packages against cached RustSec advisory markdown files."""
    crates_dir = _resolve_crates_dir(db_root)
    if crates_dir is None:
        return False, [], [], 0
    checked = 0
    vulnerable: list[dict] = []
    informational: list[dict] = []
    for name, versions in sorted(cargo_pkgs.items()):
        adv_dir = crates_dir / name
        if not adv_dir.is_dir():
            continue
        for md in sorted(adv_dir.glob("*.md")):
            checked += 1
            meta = _parse_advisory_md(md)
            if not meta:
                continue
            advisory = meta.get("advisory", {})
            if advisory.get("withdrawn"):
                continue
            versions_meta = meta.get("versions", {})
            affected_vers = [v for v in sorted(versions) if _is_version_vulnerable(v, versions_meta)]
            if not affected_vers:
                continue
            entry = {
                "crate": name,
                "affected_versions": affected_vers,
                "id": advisory.get("id"),
                "title": advisory.get("title"),
                "informational": advisory.get("informational"),
                "patched": list(versions_meta.get("patched", ())),
                "unaffected": list(versions_meta.get("unaffected", ())),
            }
            info_kind = advisory.get("informational")
            # Memory-unsoundness advisories are security-critical and must fail audit.
            if info_kind and info_kind != "unsound":
                informational.append(entry)
            else:
                vulnerable.append(entry)
    return True, vulnerable, informational, checked


def audit_lockfile(lockfile_path: Path) -> tuple[bool, list[str]]:
    errors: list[str] = []
    data = tomllib.loads(lockfile_path.read_text(encoding="utf-8"))
    if data.get("meta", {}).get("schema") != "legal-lockfile/1":
        errors.append("invalid_lockfile_schema")
    code = data.get("code", {})
    if not code.get("no_copyleft_gpl_in_core", False):
        errors.append("copyleft_guard_disabled")
    datasets = data.get("data", {})
    if not isinstance(datasets, dict) or not datasets:
        errors.append("missing_data_section")
    for name, entry in datasets.items():
        if entry.get("fz152_localization") != "RU":
            errors.append(f"fz152_non_ru_localization:{name}")
        pii = entry.get("pii_classification")
        if pii in ("possible_pii", "pii", "sensitive_pii") and entry.get("training_allowed") is True:
            errors.append(f"pii_training_forbidden:{name}")
        if not entry.get("license"):
            errors.append(f"missing_data_license:{name}")
    return len(errors) == 0, errors


def audit_deny_toml(deny_path: Path) -> tuple[bool, list[str]]:
    errors: list[str] = []
    data = tomllib.loads(deny_path.read_text(encoding="utf-8"))
    allowed = set(data.get("licenses", {}).get("allow", ()))
    if not allowed:
        errors.append("empty_license_allowlist")
    for forbidden in FORBIDDEN_COPYLEFT_LICENSES:
        if forbidden in allowed:
            errors.append(f"copyleft_license_allowed:{forbidden}")
    if data.get("bans", {}).get("wildcards") != "deny":
        errors.append("wildcards_not_denied")
    if data.get("sources", {}).get("unknown-registry") != "deny":
        errors.append("unknown_registry_not_denied")
    if data.get("sources", {}).get("unknown-git") != "deny":
        errors.append("unknown_git_not_denied")
    if data.get("advisories", {}).get("yanked") != "deny":
        errors.append("yanked_not_denied")
    return len(errors) == 0, errors


def _check_pinned_security(cargo_pkgs: dict[str, set[str]], db_root: Path) -> dict:
    """Explicitly check pinned RustSec advisories and key crate versions."""
    versions = {name: sorted(cargo_pkgs.get(name, ())) for name in PINNED_KEY_CRATES}
    crates_dir = _resolve_crates_dir(db_root)
    advisories: dict[str, dict] = {}
    for adv_id, crate in PINNED_SECURITY_ADVISORIES:
        vers = sorted(cargo_pkgs.get(crate, ()))
        if crates_dir is None:
            advisories[adv_id] = {"crate": crate, "versions": vers, "status": "advisory_db_missing"}
            continue
        md = crates_dir / crate / f"{adv_id}.md"
        if not md.is_file():
            advisories[adv_id] = {"crate": crate, "versions": vers, "status": "not_in_db"}
            continue
        meta = _parse_advisory_md(md) or {}
        vmeta = meta.get("versions", {})
        affected = [v for v in vers if _is_version_vulnerable(v, vmeta)]
        status = "vulnerable" if affected else ("patched_or_unaffected" if vers else "not_present")
        advisories[adv_id] = {
            "crate": crate,
            "versions": vers,
            "affected_versions": affected,
            "patched": list(vmeta.get("patched", ())),
            "unaffected": list(vmeta.get("unaffected", ())),
            "status": status,
        }
    return {"key_crates": versions, "advisories": advisories}


def _audit_system_libarchive() -> dict:
    """Inspect host libarchive13 package version and Debian security changelog for target CVEs."""
    base = {
        "package": None,
        "version": None,
        "patched_cves": [],
        "unconfirmed_cves": list(TARGET_LIBARCHIVE_CVES),
    }
    dpkg = shutil.which("dpkg-query")
    if not dpkg:
        return {**base, "status": "dpkg_query_unavailable"}
    try:
        res = subprocess.run(  # noqa: S603
            [dpkg, "-W", "-f=${Package} ${Version}\n", "libarchive13t64", "libarchive13"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return {**base, "status": "dpkg_query_failed"}
    pkg, version = None, None
    for line in res.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[1]:
            pkg, version = parts[0], parts[1]
            break
    if not pkg:
        return {**base, "status": "not_installed"}
    changelog = Path(f"/usr/share/doc/{pkg}/changelog.Debian.gz")
    changelog_text = ""
    if changelog.is_file():
        try:
            changelog_text = gzip.decompress(changelog.read_bytes()).decode("utf-8", errors="replace")
        except OSError:
            changelog_text = ""
    patched = [cve for cve in TARGET_LIBARCHIVE_CVES if cve in changelog_text]
    unconfirmed = [cve for cve in TARGET_LIBARCHIVE_CVES if cve not in changelog_text]
    return {
        "package": pkg,
        "version": version,
        "patched_cves": patched,
        "unconfirmed_cves": unconfirmed,
        "status": "ok" if changelog_text else "changelog_missing",
    }


def _iter_poppler_scan_paths(root: Path) -> list[Path]:
    paths: list[Path] = []
    scan_specs = (
        (root / "adapters/ocr", ("*.py",)),
        (root / "crates", ("*.rs",)),
        (root / "bins", ("*.rs",)),
        (root / "ops", ("*.py", "*.sh")),
    )
    for base, globs in scan_specs:
        if base.is_dir():
            for pat in globs:
                paths.extend(sorted(base.rglob(pat)))
    tests_dir = root / "tests"
    if tests_dir.is_dir():
        paths.extend(sorted(tests_dir.glob("verify*.sh")))
    return paths


def _audit_no_gpl_poppler(root: Path) -> dict:
    """Ensure core Rust, OCR, ops, and verify scripts have zero GPL Poppler references."""
    violations: list[str] = []
    for path in _iter_poppler_scan_paths(root):
        text = path.read_text(encoding="utf-8", errors="replace")
        for pat in POPPLER_FORBIDDEN_TOKENS:
            if pat in text:
                violations.append(f"{path.relative_to(root).as_posix()}:{pat}")
    return {
        "poppler_gpl_free": len(violations) == 0,
        "poppler_violations": violations,
    }


def _audit_client_workspace(root: Path, db_root: Path) -> dict:
    """Audit standalone apps/client Cargo.toml, Cargo.lock, and deny.toml."""
    client_dir = root / "apps/client"
    if not client_dir.is_dir():
        return {"present": False, "ok": True}
    lock_path = client_dir / "Cargo.lock"
    manifest_path = client_dir / "Cargo.toml"
    deny_path = client_dir / "deny.toml"
    errors: list[str] = []
    pkgs: dict[str, set[str]] = {}
    if lock_path.is_file():
        pkgs = _parse_cargo_lock(lock_path)
    else:
        errors.append("missing_client_cargo_lock")
    forbidden_db_deps: list[str] = []
    if manifest_path.is_file():
        manifest_text = manifest_path.read_text(encoding="utf-8")
        for dep in CLIENT_FORBIDDEN_DB_DEPS:
            if re.search(rf"^\s*{re.escape(dep)}\s*=", manifest_text, re.M):
                forbidden_db_deps.append(dep)
        if forbidden_db_deps:
            errors.append(f"forbidden_client_db_deps:{','.join(forbidden_db_deps)}")
    else:
        errors.append("missing_client_cargo_toml")
    deny_ok, deny_errors = audit_deny_toml(deny_path) if deny_path.is_file() else (False, ["missing_client_deny_toml"])
    if not deny_ok:
        errors.extend(f"client_deny:{e}" for e in deny_errors)
    ignored_ids: set[str] = set()
    if deny_path.is_file():
        deny_data = tomllib.loads(deny_path.read_text(encoding="utf-8"))
        raw_ignore = deny_data.get("advisories", {}).get("ignore", ())
        for item in raw_ignore:
            if isinstance(item, str):
                ignored_ids.add(item)
            elif isinstance(item, dict) and isinstance(item.get("id"), str):
                ignored_ids.add(item["id"])
    adv_scanned, all_vuln_advs, info_advs, adv_checked = _check_offline_advisories(pkgs, db_root)
    vuln_advs = [entry for entry in all_vuln_advs if entry["id"] not in ignored_ids]
    ignored_advs = [entry for entry in all_vuln_advs if entry["id"] in ignored_ids]
    return {
        "present": True,
        "ok": not errors and deny_ok and not vuln_advs,
        "cargo_packages": len(pkgs),
        "deny_toml_ok": deny_ok,
        "deny_errors": deny_errors,
        "forbidden_db_deps": forbidden_db_deps,
        "advisory_db_scanned": adv_scanned,
        "advisories_checked": adv_checked,
        "vulnerable_advisories_count": len(vuln_advs),
        "vulnerable_advisories": vuln_advs,
        "ignored_advisories_count": len(ignored_advs),
        "ignored_advisories": ignored_advs,
        "informational_advisories_count": len(info_advs),
        "errors": errors,
    }


def _partition_active_advisories(
    all_vuln_advs: list[dict], active_pkgs: dict[str, set[str]] | None
) -> tuple[list[dict], list[dict]]:
    if active_pkgs is None:
        return list(all_vuln_advs), []
    active: list[dict] = []
    inactive: list[dict] = []
    for entry in all_vuln_advs:
        active_vers = active_pkgs.get(entry["crate"], set())
        matched = [v for v in entry["affected_versions"] if v in active_vers]
        if matched:
            active.append({**entry, "affected_versions": matched})
        else:
            inactive.append(entry)
    return active, inactive
