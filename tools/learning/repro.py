"""Offline reproducibility and supply-chain verifier for the two-contour learning stack."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any

from adapters.ocr.engines.paddle_runner import verify_paddle_manifests
from tools.audit_stitching_deps import (
    DEFAULT_FORBIDDEN_LICENSES,
    audit_package_licenses,
    audit_wheel_file,
)

from . import isolate

ROOT = Path(__file__).resolve().parents[2]
LEARNING_ENGINES_DIR = ROOT / "engines/learning"
DEFAULT_REQUIREMENTS = LEARNING_ENGINES_DIR / "requirements-cpu.txt"
CONTOUR_A_REQUIREMENTS = LEARNING_ENGINES_DIR / "requirements-contour-a.txt"
CONTOUR_B_REQUIREMENTS = LEARNING_ENGINES_DIR / "requirements-contour-b-gpu.txt"

_DIST_QUERY_SCRIPT = (
    "import importlib.metadata as m, json; "
    "print(json.dumps({d.metadata['Name']: d.version for d in m.distributions() if d.metadata.get('Name')}))"
)


def normalize_pkg_name(name: str) -> str:
    """PEP 503 package name normalization."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _version_matches(actual: str | None, expected: str) -> bool:
    """Match strict pinned version, allowing `+cpu` local tag when pin has no local tag."""
    if actual is None:
        return False
    if actual == expected:
        return True
    return "+" not in expected and actual == f"{expected}+cpu"


def parse_requirements(path: Path = DEFAULT_REQUIREMENTS) -> dict[str, str]:
    """Parse strict `pkg==ver` pins, failing closed on any unpinned requirement."""
    pins: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "==" not in line or line.startswith("-"):
            raise ValueError(f"unpinned requirement line: {line}")
        name, ver = line.split("==", 1)
        norm = normalize_pkg_name(name.strip())
        if not norm or not ver.strip():
            raise ValueError(f"invalid requirement pin: {line}")
        pins[norm] = ver.strip()
    if not pins:
        raise ValueError("empty requirements file")
    return pins


def verify_learning_manifests(base_dir: Path = LEARNING_ENGINES_DIR) -> dict[str, str]:
    """Verify `engines/learning/SHA256SUMS` against files on disk."""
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
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f"sha256 mismatch for {rel}: {actual} != {expected}")
        verified[rel] = actual
    if not verified:
        raise ValueError("empty learning SHA256SUMS")
    return verified


def audit_learning_wheels(
    wheel_dir: Path | str,
    *,
    base_dir: Path = LEARNING_ENGINES_DIR,
    expected_hashes: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Audit offline `.whl` files for SHA-256 integrity, forbidden `.pth` files, and licenses."""
    verify_learning_manifests(base_dir)
    pkg_doc = json.loads((base_dir / "packages.json").read_text(encoding="utf-8"))
    policy = pkg_doc.get("supply_chain_policy") or {}
    forbidden = tuple(policy.get("forbidden_licenses") or DEFAULT_FORBIDDEN_LICENSES)
    reject_pth = bool(policy.get("reject_pth_files", True))
    pkg_errors = audit_package_licenses(pkg_doc, forbidden)

    hashes: dict[str, str] = dict(expected_hashes or {})
    if expected_hashes is None:
        for spec in (pkg_doc.get("packages") or {}).values():
            for wname, digest in (spec.get("wheels") or {}).items():
                hashes[wname] = digest

    wdir = Path(wheel_dir)
    results = []
    for whl in sorted(wdir.glob("*.whl")):
        exp = hashes.get(whl.name, "")
        if not exp:
            results.append(
                {
                    "wheel_name": whl.name,
                    "passed": False,
                    "errors": ["unpinned_wheel_sha256"],
                }
            )
            continue
        res = audit_wheel_file(
            whl,
            expected_sha256=exp,
            forbidden_licenses=forbidden,
            reject_pth=reject_pth,
        )
        results.append(res.to_dict())
    passed = not pkg_errors and all(r["passed"] for r in results)
    return {"passed": passed, "package_errors": pkg_errors, "wheels": results}


def check_python_env(
    env_dir: Path | str,
    requirements_path: Path = DEFAULT_REQUIREMENTS,
) -> dict[str, Any]:
    """Check installed distributions in `env_dir` against strict pins without needing pip."""
    env_path = Path(env_dir)
    py_bin = env_path / "bin/python"
    if not py_bin.is_file():
        py_bin = env_path / "bin/python3"
    req_bytes = requirements_path.read_bytes()
    req_sha = hashlib.sha256(req_bytes).hexdigest()
    pins = parse_requirements(requirements_path)
    if not py_bin.is_file():
        return {
            "ok": False,
            "env_dir": str(env_path),
            "requirements_sha256": req_sha,
            "matched": 0,
            "total": len(pins),
            "mismatches": {"__python__": "missing"},
            "extra": {},
        }
    proc = subprocess.run(  # noqa: S603
        [str(py_bin), "-B", "-c", _DIST_QUERY_SCRIPT],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        return {
            "ok": False,
            "env_dir": str(env_path),
            "requirements_sha256": req_sha,
            "matched": 0,
            "total": len(pins),
            "mismatches": {"__python__": f"exit_{proc.returncode}"},
            "extra": {},
        }
    raw_installed = json.loads(proc.stdout)
    installed = {normalize_pkg_name(k): v for k, v in raw_installed.items()}
    mismatches = {
        pkg: {"expected": ver, "actual": installed.get(pkg)}
        for pkg, ver in sorted(pins.items())
        if not _version_matches(installed.get(pkg), ver)
    }
    extra = {pkg: ver for pkg, ver in sorted(installed.items()) if pkg not in pins}
    return {
        "ok": not mismatches,
        "env_dir": str(env_path),
        "requirements_sha256": req_sha,
        "matched": len(pins) - len(mismatches),
        "total": len(pins),
        "mismatches": mismatches,
        "extra": extra,
    }


def check_bwrap() -> dict[str, Any]:
    """Probe read-only unprivileged `bwrap` sandbox execution."""
    cmd = [
        "bwrap",
        "--unshare-all",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--",
        "/usr/bin/true",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)  # noqa: S603
    except FileNotFoundError:
        return {"ok": False, "reason": "bwrap_missing"}
    return {"ok": proc.returncode == 0, "returncode": proc.returncode}


def verify_reproducibility(
    *,
    env_dir: Path | str | None = None,
    requirements_path: Path = DEFAULT_REQUIREMENTS,
    require_python_pins: bool = True,
) -> dict[str, Any]:
    """Aggregate reproducibility checks across manifests, python pins, and bwrap."""
    try:
        paths = isolate.resolve_runtime_paths(
            env_dir=env_dir,
            require_existing=False,
            allow_system_python=not require_python_pins,
        )
        env_path = paths["env_dir"]
    except (FileNotFoundError, ValueError):
        env_path = Path(env_dir) if env_dir is not None else (isolate.WORK / "env")
    learn_sums = verify_learning_manifests()
    paddle_sums = verify_paddle_manifests()
    python_res = check_python_env(env_path, requirements_path=requirements_path)
    bwrap_res = check_bwrap()
    ok = bool(learn_sums and paddle_sums and bwrap_res["ok"] and (python_res["ok"] or not require_python_pins))
    return {
        "ok": ok,
        "learning_manifests": {"ok": bool(learn_sums), "count": len(learn_sums)},
        "paddle_manifests": {"ok": bool(paddle_sums), "count": len(paddle_sums)},
        "python": python_res,
        "bwrap": bwrap_res,
    }
