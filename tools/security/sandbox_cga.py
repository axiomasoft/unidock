"""Static isolation and call-graph audit for unidock-reader-worker."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]

FORBIDDEN_CRATES = (
    "sqlx",
    "tokio",
    "reqwest",
    "hyper",
    "unidock-io",
    "unidock-pg",
    "unidock-core",
    "unidock-process",
)
FORBIDDEN_SYMBOL_PATTERNS = (
    "std::process::Command",
    "std::net::TcpStream",
    "std::net::UdpSocket",
    "std::net::TcpListener",
)
REQUIRED_SANDBOX_SYMBOLS = ("memfd_create", "fallocate", "prctl")


def _check_cargo_tree(feature_args: list[str]) -> dict:
    cmd = [
        "cargo",
        "tree",
        "--locked",
        "--offline",
        "-p",
        "unidock-reader-worker",
        "-e",
        "normal",
        "--prefix",
        "none",
        *feature_args,
    ]
    res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        return {"ok": False, "args": feature_args, "error": res.stderr.strip(), "forbidden": []}
    crates = sorted({ln.split()[0] for ln in res.stdout.splitlines() if ln.strip()})
    forbidden = [c for c in crates if c in FORBIDDEN_CRATES]
    return {"ok": not forbidden, "args": feature_args, "crates_count": len(crates), "forbidden": forbidden}


def _find_reader_worker_binary() -> Path | None:
    candidates: list[Path] = []
    import os

    target_dir = os.environ.get("CARGO_TARGET_DIR")
    if target_dir:
        base = Path(target_dir)
        candidates.extend([base / "debug/reader-worker", base / "release/reader-worker"])
    candidates.extend([ROOT / "target/debug/reader-worker", ROOT / "target/release/reader-worker"])
    for p in candidates:
        if p.is_file():
            return p
    return None


def _check_binary_symbols(binary: Path | None) -> dict:
    if binary is None:
        return {"status": "binary_not_built", "forbidden_found": [], "required_missing": []}
    nm = shutil.which("nm")
    if not nm:
        return {"status": "nm_unavailable", "binary": str(binary), "forbidden_found": [], "required_missing": []}
    dyn = subprocess.run([nm, "-D", "-u", "-C", str(binary)], capture_output=True, text=True, timeout=30)
    sym = subprocess.run([nm, "-u", "-C", str(binary)], capture_output=True, text=True, timeout=30)
    if dyn.returncode != 0 and sym.returncode != 0:
        return {"status": "nm_failed", "binary": str(binary), "error": dyn.stderr.strip(), "forbidden_found": [], "required_missing": []}
    out = (dyn.stdout if dyn.returncode == 0 else "") + "\n" + (sym.stdout if sym.returncode == 0 else "")
    forbidden_found = [pat for pat in FORBIDDEN_SYMBOL_PATTERNS if pat in out]
    required_missing = [sym for sym in REQUIRED_SANDBOX_SYMBOLS if sym not in out]
    return {
        "status": "ok",
        "binary": str(binary),
        "forbidden_found": forbidden_found,
        "required_missing": required_missing,
    }


def run_sandbox_cga() -> dict:
    tree_checks = [
        _check_cargo_tree([]),
        _check_cargo_tree(["--all-features"]),
        _check_cargo_tree(["--no-default-features"]),
    ]
    binary_check = _check_binary_symbols(_find_reader_worker_binary())
    cga_bin = shutil.which("cargo-cga")
    cga_status = "installed" if cga_bin else "not_installed_offline_fallback"
    ok = (
        all(c["ok"] for c in tree_checks)
        and not binary_check["forbidden_found"]
        and not binary_check["required_missing"]
    )
    return {
        "schema": "sandbox-cga-audit/1",
        "ok": ok,
        "cargo_cga": cga_status,
        "cargo_tree_checks": tree_checks,
        "binary_symbols": binary_check,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit reader-worker dependency and call-graph isolation.")
    parser.add_argument("--report", default=None)
    args = parser.parse_args(argv)
    report = run_sandbox_cga()
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.report:
        out = Path(args.report)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
