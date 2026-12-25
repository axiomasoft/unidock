"""Offline supply-chain auditor for stitching/PSS manifests and Python wheels."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any
import zipfile

ROOT = Path(__file__).resolve().parents[1]
STITCHING_ENGINES_DIR = ROOT / "engines/stitching"

DEFAULT_FORBIDDEN_LICENSES: tuple[str, ...] = (
    "AGPL-3.0",
    "AGPL-3.0-only",
    "AGPL-3.0-or-later",
    "GPL-3.0",
    "GPL-3.0-only",
    "GPL-3.0-or-later",
    "SSPL",
    "BSL",
)


@dataclass(frozen=True)
class WheelAuditResult:
    wheel_name: str
    passed: bool
    sha256: str
    license_values: tuple[str, ...]
    pth_files: tuple[str, ...]
    errors: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "wheel_name": self.wheel_name,
            "passed": self.passed,
            "sha256": self.sha256,
            "license_values": list(self.license_values),
            "pth_files": list(self.pth_files),
            "errors": list(self.errors),
        }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_forbidden_license(value: str, forbidden: Sequence[str]) -> bool:
    folded = value.strip().casefold()
    if not folded:
        return False
    for bad in forbidden:
        b = bad.strip().casefold()
        if not b:
            continue
        if b == "bsl":
            if "bsl" in folded or "business source license" in folded:
                return True
        elif b == "sspl":
            if "sspl" in folded or "server side public license" in folded:
                return True
        elif b.startswith("agpl"):
            if "agpl" in folded or "affero" in folded:
                return True
        elif b.startswith("gpl"):
            if "lgpl" in folded:
                continue
            if "gpl" in folded:
                return True
        elif b in folded:
            return True
    return False


def verify_stitching_manifests(base_dir: Path = STITCHING_ENGINES_DIR) -> dict[str, str]:
    """Verify `engines/stitching/SHA256SUMS` against manifest files on disk."""
    sums_path = base_dir / "SHA256SUMS"
    if not sums_path.is_file() or sums_path.is_symlink():
        raise FileNotFoundError(f"missing {sums_path}")
    verified: dict[str, str] = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw:
            continue
        expected, rel = raw.split("  ", 1)
        target = base_dir / rel
        if not target.is_file() or target.is_symlink():
            raise ValueError(f"missing manifest file: {rel}")
        actual = _sha256_file(target)
        if actual != expected:
            raise ValueError(f"sha256 mismatch for {rel}: {actual} != {expected}")
        verified[rel] = actual
    if not verified:
        raise ValueError("empty stitching SHA256SUMS")
    return verified


def audit_package_licenses(
    packages_doc: Mapping[str, Any],
    forbidden_licenses: Iterable[str] = DEFAULT_FORBIDDEN_LICENSES,
) -> list[str]:
    """Fail closed if any declared package license is missing or forbidden."""
    forbidden = tuple(forbidden_licenses)
    errors: list[str] = []
    packages = packages_doc.get("packages")
    if not isinstance(packages, Mapping) or not packages:
        return ["missing_packages_map"]
    for name, spec in sorted(packages.items()):
        if not isinstance(spec, Mapping):
            errors.append(f"{name}:invalid_spec")
            continue
        lic = str(spec.get("license") or "").strip()
        if not lic:
            errors.append(f"{name}:missing_license")
        elif _is_forbidden_license(lic, forbidden):
            errors.append(f"{name}:forbidden_license:{lic}")
        if spec.get("pth_allowed") is not False:
            errors.append(f"{name}:pth_must_be_false")
        if spec.get("in_git") is not False:
            errors.append(f"{name}:in_git_must_be_false")
    return errors


def _extract_wheel_licenses(zf: zipfile.ZipFile) -> tuple[str, ...]:
    found: list[str] = []
    for name in zf.namelist():
        parts = name.split("/")
        if len(parts) == 2 and parts[0].endswith(".dist-info") and parts[1] == "METADATA":
            text = zf.read(name).decode("utf-8", errors="replace")
            for line in text.splitlines():
                if not line:
                    break
                if line.startswith("License:") or line.startswith("License-Expression:"):
                    _, _, val = line.partition(":")
                    val = val.strip()
                    if val and val.upper() != "UNKNOWN":
                        found.append(val)
                elif line.startswith("Classifier:") and "License ::" in line:
                    _, _, val = line.partition("License ::")
                    val = val.strip()
                    if val:
                        found.append(val)
    return tuple(found)


def audit_wheel_file(
    wheel_path: Path | str,
    *,
    expected_sha256: str,
    forbidden_licenses: Iterable[str] = DEFAULT_FORBIDDEN_LICENSES,
    reject_pth: bool = True,
) -> WheelAuditResult:
    """Audit a single `.whl` archive for SHA-256 integrity, forbidden `.pth` files, and license."""
    path = Path(wheel_path)
    errors: list[str] = []
    if not path.is_file() or path.is_symlink():
        return WheelAuditResult(path.name, False, "", (), (), ("wheel_missing_or_symlink",))
    actual_sha = _sha256_file(path)
    if expected_sha256.strip().lower() != actual_sha:
        errors.append(f"sha256_mismatch:{actual_sha}!={expected_sha256}")
    pth_files: list[str] = []
    licenses: tuple[str, ...] = ()
    try:
        with zipfile.ZipFile(path, "r") as zf:
            for member in zf.namelist():
                if member.lower().endswith(".pth"):
                    pth_files.append(member)
            licenses = _extract_wheel_licenses(zf)
    except (zipfile.BadZipFile, OSError) as exc:
        errors.append(f"invalid_wheel_archive:{type(exc).__name__}")
    if reject_pth and pth_files:
        errors.append(f"forbidden_pth_entries:{len(pth_files)}")
    if not licenses:
        errors.append("missing_wheel_license")
    else:
        forbidden = tuple(forbidden_licenses)
        for lic in licenses:
            if _is_forbidden_license(lic, forbidden):
                errors.append(f"forbidden_license:{lic}")
    return WheelAuditResult(
        wheel_name=path.name,
        passed=not errors,
        sha256=actual_sha,
        license_values=licenses,
        pth_files=tuple(sorted(pth_files)),
        errors=tuple(errors),
    )


def audit_wheel_directory(
    wheel_dir: Path | str,
    *,
    base_dir: Path = STITCHING_ENGINES_DIR,
    expected_hashes: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Batch-audit a directory of offline `.whl` files against `engines/stitching/` policy."""
    verify_stitching_manifests(base_dir)
    manifest = json.loads((base_dir / "manifest.json").read_text(encoding="utf-8"))
    packages_doc = json.loads((base_dir / manifest["packages"]).read_text(encoding="utf-8"))
    policy = manifest["supply_chain_policy"]
    forbidden = tuple(policy["forbidden_licenses"])
    reject_pth = bool(policy["reject_pth_files"])

    pkg_errors = audit_package_licenses(packages_doc, forbidden)
    hashes: dict[str, str] = {}
    if expected_hashes is not None:
        hashes.update(expected_hashes)
    else:
        for spec in packages_doc.get("packages", {}).values():
            for wname, digest in (spec.get("wheels") or {}).items():
                hashes[wname] = digest

    wdir = Path(wheel_dir)
    results: list[WheelAuditResult] = []
    for whl in sorted(wdir.glob("*.whl")):
        exp = hashes.get(whl.name, "")
        if not exp:
            results.append(
                WheelAuditResult(whl.name, False, _sha256_file(whl), (), (), ("unpinned_wheel_sha256",))
            )
            continue
        results.append(
            audit_wheel_file(
                whl,
                expected_sha256=exp,
                forbidden_licenses=forbidden,
                reject_pth=reject_pth,
            )
        )
    passed = not pkg_errors and all(r.passed for r in results)
    return {
        "passed": passed,
        "package_errors": pkg_errors,
        "wheels": [r.to_dict() for r in results],
    }
