"""Offline supply-chain, license, and 152-FZ compliance auditor."""

from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[2]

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


def _parse_cargo_lock(path: Path) -> dict[str, set[str]]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    pkgs: dict[str, set[str]] = {}
    for pkg in data.get("package", ()):
        name = pkg.get("name", "")
        ver = pkg.get("version", "")
        if name and ver:
            pkgs.setdefault(name, set()).add(ver)
    return pkgs


def _parse_semver(ver: str) -> tuple[int, int, int, tuple[int | str, ...]] | None:
    """Parse a core semver version (ignoring +build metadata)."""
    core = ver.strip().lstrip("v").split("+", 1)[0]
    if not core:
        return None
    if "-" in core:
        num_part, pre_part = core.split("-", 1)
        pre_items: list[int | str] = []
        for tok in pre_part.split("."):
            pre_items.append(int(tok) if tok.isdigit() else tok)
        pre = tuple(pre_items)
    else:
        num_part = core
        pre = ()
    parts = num_part.split(".")
    nums: list[int] = []
    for p in parts:
        if not p.isdigit():
            return None
        nums.append(int(p))
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2], pre)


def _cmp_semver(a: tuple[int, int, int, tuple[int | str, ...]], b: tuple[int, int, int, tuple[int | str, ...]]) -> int:
    if a[:3] != b[:3]:
        return -1 if a[:3] < b[:3] else 1
    ap, bp = a[3], b[3]
    if not ap and not bp:
        return 0
    if not ap:
        return 1
    if not bp:
        return -1
    for x, y in zip(ap, bp):
        if x == y:
            continue
        if isinstance(x, int) and isinstance(y, int):
            return -1 if x < y else 1
        if isinstance(x, int):
            return -1
        if isinstance(y, int):
            return 1
        return -1 if x < y else 1
    return -1 if len(ap) < len(bp) else (1 if len(ap) > len(bp) else 0)


def _match_atom(ver_str: str, atom: str) -> bool:
    """Match a single semver comparator like '>= 1.2.3', '<2.0', '^0.4.1', '~1.2.0', '=1.0.0'."""
    atom = atom.strip()
    if not atom or atom == "*":
        return True
    v = _parse_semver(ver_str)
    if v is None:
        return False
    for op in (">=", "<=", "!=", "==", "=", ">", "<", "^", "~"):
        if atom.startswith(op):
            target_str = atom[len(op) :].strip()
            break
    else:
        op = "^"
        target_str = atom
    raw_nums = target_str.split("-", 1)[0].split("+")[0].split(".")
    t = _parse_semver(target_str)
    if t is None:
        return False
    c = _cmp_semver(v, t)
    if op == ">=":
        return c >= 0
    if op == "<=":
        return c <= 0
    if op == ">":
        return c > 0
    if op == "<":
        return c < 0
    if op in ("=", "=="):
        return c == 0
    if op == "!=":
        return c != 0
    if op == "^":
        if c < 0:
            return False
        maj, mn, pa, _ = t
        if maj > 0:
            upper = (maj + 1, 0, 0, ())
        elif mn > 0:
            upper = (0, mn + 1, 0, ())
        else:
            upper = (0, 0, pa + 1, ())
        return _cmp_semver(v, upper) < 0
    if op == "~":
        if c < 0:
            return False
        maj, mn, _, _ = t
        upper = (maj + 1, 0, 0, ()) if len(raw_nums) == 1 else (maj, mn + 1, 0, ())
        return _cmp_semver(v, upper) < 0
    return False


def _matches_any_req(ver_str: str, reqs: list[str]) -> bool:
    """Return True if ver_str satisfies at least one Cargo VersionReq string."""
    for req in reqs:
        atoms = [a.strip() for a in req.split(",") if a.strip()]
        if atoms and all(_match_atom(ver_str, a) for a in atoms):
            return True
    return False


def _is_version_vulnerable(ver_str: str, versions_meta: dict) -> bool:
    """Return True if ver_str is NOT covered by [versions].patched or [versions].unaffected."""
    patched = [str(r) for r in versions_meta.get("patched", ()) if r]
    unaffected = [str(r) for r in versions_meta.get("unaffected", ()) if r]
    if unaffected and _matches_any_req(ver_str, unaffected):
        return False
    if patched and _matches_any_req(ver_str, patched):
        return False
    # If patched is empty and unaffected is empty, advisory applies to all versions.
    return True


def _check_offline_advisories(
    cargo_pkgs: dict[str, set[str]], db_root: Path
) -> tuple[bool, list[dict], list[dict], int]:
    """Scans Cargo.lock packages against cached RustSec advisory markdown files."""
    if not db_root.is_dir():
        return False, [], [], 0
    dbs = sorted(p for p in db_root.iterdir() if (p / "crates").is_dir())
    if not dbs:
        return False, [], [], 0
    crates_dir = dbs[0] / "crates"
    checked = 0
    vulnerable: list[dict] = []
    informational: list[dict] = []
    for name, versions in sorted(cargo_pkgs.items()):
        adv_dir = crates_dir / name
        if not adv_dir.is_dir():
            continue
        for md in sorted(adv_dir.glob("*.md")):
            checked += 1
            text = md.read_text(encoding="utf-8", errors="replace")
            if not text.startswith("```toml"):
                continue
            parts = text.split("```", 2)
            if len(parts) < 3:
                continue
            meta_toml = parts[1].removeprefix("toml").strip()
            try:
                meta = tomllib.loads(meta_toml)
            except Exception:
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
            if advisory.get("informational"):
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
    for forbidden in ("GPL-2.0", "GPL-3.0", "AGPL-3.0"):
        if forbidden in allowed:
            errors.append(f"copyleft_license_allowed:{forbidden}")
    if data.get("bans", {}).get("wildcards") != "deny":
        errors.append("wildcards_not_denied")
    if data.get("sources", {}).get("unknown-registry") != "deny":
        errors.append("unknown_registry_not_denied")
    return len(errors) == 0, errors


def _active_cargo_packages() -> dict[str, set[str]] | None:
    """Return packages actually reachable in the workspace graph with --all-features."""
    try:
        res = subprocess.run(
            [
                "cargo",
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
            name = parts[0]
            ver = parts[1].lstrip("v")
            pkgs.setdefault(name, set()).add(ver)
    return pkgs


def _check_pinned_security(cargo_pkgs: dict[str, set[str]], db_root: Path) -> dict:
    """Explicitly check pinned RustSec advisories and key crate versions."""
    versions = {name: sorted(cargo_pkgs.get(name, ())) for name in PINNED_KEY_CRATES}
    dbs = sorted(p for p in db_root.iterdir() if (p / "crates").is_dir()) if db_root.is_dir() else []
    crates_dir = dbs[0] / "crates" if dbs else None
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
        text = md.read_text(encoding="utf-8", errors="replace")
        parts = text.split("```", 2) if text.startswith("```toml") else []
        meta = tomllib.loads(parts[1].removeprefix("toml").strip()) if len(parts) >= 3 else {}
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
    dpkg = shutil.which("dpkg-query")
    if not dpkg:
        return {
            "package": None,
            "version": None,
            "patched_cves": [],
            "unconfirmed_cves": list(TARGET_LIBARCHIVE_CVES),
            "status": "dpkg_query_unavailable",
        }
    try:
        res = subprocess.run(
            [dpkg, "-W", "-f=${Package} ${Version}\n", "libarchive13t64", "libarchive13"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return {
            "package": None,
            "version": None,
            "patched_cves": [],
            "unconfirmed_cves": list(TARGET_LIBARCHIVE_CVES),
            "status": "dpkg_query_failed",
        }
    pkg, version = None, None
    for line in res.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[1]:
            pkg, version = parts[0], parts[1]
            break
    if not pkg:
        return {
            "package": None,
            "version": None,
            "patched_cves": [],
            "unconfirmed_cves": list(TARGET_LIBARCHIVE_CVES),
            "status": "not_installed",
        }
    patched: list[str] = []
    unconfirmed: list[str] = []
    changelog = Path(f"/usr/share/doc/{pkg}/changelog.Debian.gz")
    changelog_text = ""
    if changelog.is_file():
        try:
            changelog_text = gzip.decompress(changelog.read_bytes()).decode("utf-8", errors="replace")
        except OSError:
            changelog_text = ""
    for cve in TARGET_LIBARCHIVE_CVES:
        if cve in changelog_text:
            patched.append(cve)
        else:
            unconfirmed.append(cve)
    return {
        "package": pkg,
        "version": version,
        "patched_cves": patched,
        "unconfirmed_cves": unconfirmed,
        "status": "ok" if changelog_text else "changelog_missing",
    }


def _audit_no_gpl_poppler_in_ocr() -> dict:
    """Ensure adapters/ocr/ has zero references to GPL Poppler binaries or fontconfig dirs."""
    forbidden = ("/usr/bin/pdftoppm", "/usr/bin/pdfinfo", "/usr/share/poppler")
    ocr_dir = ROOT / "adapters/ocr"
    violations: list[str] = []
    if ocr_dir.is_dir():
        for py in sorted(ocr_dir.rglob("*.py")):
            text = py.read_text(encoding="utf-8")
            for pat in forbidden:
                if pat in text:
                    violations.append(f"{py.relative_to(ROOT).as_posix()}:{pat}")
    return {
        "poppler_gpl_free": len(violations) == 0,
        "poppler_violations": violations,
    }


def run_audit(report_path: Path | None = None) -> dict:
    cargo_pkgs = _parse_cargo_lock(ROOT / "Cargo.lock")
    active_pkgs = _active_cargo_packages()
    lock_ok, lock_errors = audit_lockfile(ROOT / "lockfile.toml")
    deny_ok, deny_errors = audit_deny_toml(ROOT / "deny.toml")
    poppler_info = _audit_no_gpl_poppler_in_ocr()
    db_root = Path.home() / ".cargo/advisory-dbs"
    adv_scanned, all_vuln_advs, informational_advs, adv_checked = _check_offline_advisories(
        cargo_pkgs, db_root
    )
    pinned_checks = _check_pinned_security(cargo_pkgs, db_root)
    libarchive_info = _audit_system_libarchive()
    active_vuln_advs: list[dict] = []
    inactive_vuln_advs: list[dict] = []
    for entry in all_vuln_advs:
        if active_pkgs is not None:
            active_vers = active_pkgs.get(entry["crate"], set())
            matched_active = [v for v in entry["affected_versions"] if v in active_vers]
            if matched_active:
                active_vuln_advs.append({**entry, "affected_versions": matched_active})
            else:
                inactive_vuln_advs.append(entry)
        else:
            active_vuln_advs.append(entry)

    external_tools: dict[str, str] = {}
    for tool in ("cargo-audit", "cargo-deny"):
        found = shutil.which(tool)
        if found:
            res = subprocess.run([found], cwd=ROOT, capture_output=True, text=True, timeout=60)
            external_tools[tool] = "ok" if res.returncode == 0 else f"exit_{res.returncode}"
        else:
            external_tools[tool] = "not_installed_offline_fallback"

    report = {
        "schema": "supply-chain-audit/1",
        "ok": lock_ok and deny_ok and poppler_info["poppler_gpl_free"] and len(active_vuln_advs) == 0,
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
    args = parser.parse_args(argv)
    report = run_audit(ROOT / args.report)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
