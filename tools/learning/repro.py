"""Offline reproducibility verifier for the isolated CPU learning environment."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
from typing import Any

from adapters.wire import sha
from . import isolate

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REQUIREMENTS = ROOT / "engines/learning/requirements.txt"
DEFAULT_ENGINE_DIR = ROOT / "engines/tesseract"

_DIST_QUERY_SCRIPT = (
    "import importlib.metadata as m, json; "
    "print(json.dumps({d.metadata['Name']: d.version for d in m.distributions() if d.metadata.get('Name')}))"
)


def normalize_pkg_name(name: str) -> str:
    """PEP 503 package name normalization."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_requirements(path: Path = DEFAULT_REQUIREMENTS) -> dict[str, str]:
    """Parses strict `pkg==ver` pins, failing closed on any unpinned requirement."""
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


def check_python_env(
    env_dir: Path | str,
    requirements_path: Path = DEFAULT_REQUIREMENTS,
) -> dict[str, Any]:
    """Checks installed distributions in `env_dir` against strict pins without needing pip."""
    env_path = Path(env_dir)
    py_bin = env_path / "bin/python"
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
    proc = subprocess.run(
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
        if installed.get(pkg) != ver
    }
    extra = {
        pkg: ver
        for pkg, ver in sorted(installed.items())
        if pkg not in pins
    }
    matched = len(pins) - len(mismatches)
    return {
        "ok": not mismatches,
        "env_dir": str(env_path),
        "requirements_sha256": req_sha,
        "matched": matched,
        "total": len(pins),
        "mismatches": mismatches,
        "extra": extra,
    }


def check_tesseract_env(
    tess_root: Path | str | None = None,
    engine_dir: Path = DEFAULT_ENGINE_DIR,
) -> dict[str, Any]:
    """Verifies `engines/tesseract/build.sh` syntax and `control.lock` SHA-256 digests."""
    root = Path(tess_root) if tess_root is not None else isolate.TESS_BUILD
    control_lock = engine_dir / "control.lock"
    best_lock = engine_dir / "best.lock"
    build_sh = engine_dir / "build.sh"
    if not control_lock.is_file() or not build_sh.is_file():
        return {
            "ok": False,
            "tess_root": str(root),
            "checked": 0,
            "mismatches": ["missing_engine_manifest"],
            "build_sh_valid": False,
            "control_lock_sha256": None,
        }
    syntax = subprocess.run(["bash", "-n", str(build_sh)], capture_output=True, text=True, timeout=15, check=False)
    build_sh_valid = syntax.returncode == 0
    control_raw = control_lock.read_bytes()
    control_sha = hashlib.sha256(control_raw).hexdigest()
    checked = 0
    mismatches: list[str] = []
    for line in control_raw.decode("utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        expected, rel = line.split(None, 1)
        target = Path(rel) if rel.startswith("/") else (root / rel)
        checked += 1
        if not target.is_file():
            mismatches.append(f"missing:{rel}")
            continue
        actual = sha(target.read_bytes())
        if actual != expected:
            mismatches.append(f"sha_mismatch:{rel}")
    best_valid = False
    if best_lock.is_file():
        try:
            best_data = json.loads(best_lock.read_text(encoding="utf-8"))
            best_valid = bool(best_data.get("revision") and isinstance(best_data.get("sha256"), dict))
        except ValueError:
            best_valid = False
    if not best_valid:
        mismatches.append("invalid:best.lock")
    return {
        "ok": build_sh_valid and not mismatches and checked > 0,
        "tess_root": str(root),
        "checked": checked,
        "mismatches": mismatches,
        "build_sh_valid": build_sh_valid,
        "control_lock_sha256": control_sha,
    }


def check_tesstrain_box(box_script: Path | str) -> dict[str, Any]:
    """Verifies pinned SHA-256 of `tesstrain/generate_line_box.py`."""
    path = Path(box_script)
    if not path.is_file():
        return {"ok": False, "path": str(path), "expected_sha256": isolate.BOX_SHA, "actual_sha256": None}
    actual = sha(path.read_bytes())
    return {
        "ok": actual == isolate.BOX_SHA,
        "path": str(path),
        "expected_sha256": isolate.BOX_SHA,
        "actual_sha256": actual,
    }


def check_bwrap() -> dict[str, Any]:
    """Probes read-only unprivileged `bwrap` sandbox execution."""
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
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
    except FileNotFoundError:
        return {"ok": False, "reason": "bwrap_missing"}
    return {"ok": proc.returncode == 0, "returncode": proc.returncode}


def verify_reproducibility(
    *,
    env_dir: Path | str | None = None,
    tess_root: Path | str | None = None,
    box_script: Path | str | None = None,
    requirements_path: Path = DEFAULT_REQUIREMENTS,
    engine_dir: Path = DEFAULT_ENGINE_DIR,
    require_tesstrain: bool = True,
) -> dict[str, Any]:
    """Aggregates reproducibility checks across venv, Tesseract, tesstrain, and bwrap."""
    paths = isolate.resolve_runtime_paths(env_dir=env_dir, require_existing=False)
    resolved_tess_root = Path(tess_root) if tess_root is not None else isolate.TESS_BUILD
    resolved_box = Path(box_script) if box_script is not None else (paths["tesstrain_dir"] / "generate_line_box.py")

    python_res = check_python_env(paths["env_dir"], requirements_path=requirements_path)
    tess_res = check_tesseract_env(tess_root=resolved_tess_root, engine_dir=engine_dir)
    box_res = check_tesstrain_box(resolved_box)
    bwrap_res = check_bwrap()
    ok = python_res["ok"] and tess_res["ok"] and bwrap_res["ok"] and (box_res["ok"] or not require_tesstrain)
    return {
        "ok": ok,
        "python": python_res,
        "tesseract": tess_res,
        "tesstrain_box": box_res,
        "bwrap": bwrap_res,
    }
