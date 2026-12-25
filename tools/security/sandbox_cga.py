"""Static isolation and call-graph audit for reader-worker and pdf-render-worker."""

from __future__ import annotations

import argparse
import json
import os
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
FORBIDDEN_EXACT_SYMBOLS = ("posix_fallocate",)
REQUIRED_SANDBOX_SYMBOLS = ("memfd_create", "fallocate", "prctl")


def _extract_symbol_tokens(nm_output: str) -> set[str]:
    tokens: set[str] = set()
    for line in nm_output.splitlines():
        parts = line.split()
        if not parts:
            continue
        raw = parts[-1]
        base = raw.split("@", 1)[0]
        tokens.add(base)
    return tokens


def _check_cargo_tree(package: str, feature_args: list[str]) -> dict:
    cmd = [
        "cargo",
        "tree",
        "--locked",
        "--offline",
        "-p",
        package,
        "-e",
        "normal",
        "--prefix",
        "none",
        *feature_args,
    ]
    res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        return {"ok": False, "package": package, "args": feature_args, "error": res.stderr.strip(), "forbidden": []}
    crates = sorted({ln.split()[0] for ln in res.stdout.splitlines() if ln.strip()})
    forbidden = [c for c in crates if c in FORBIDDEN_CRATES]
    return {
        "ok": not forbidden,
        "package": package,
        "args": feature_args,
        "crates_count": len(crates),
        "forbidden": forbidden,
    }


def _find_binary(bin_name: str) -> Path | None:
    candidates: list[Path] = []
    target_dir = os.environ.get("CARGO_TARGET_DIR")
    if target_dir:
        base = Path(target_dir)
        candidates.extend([base / "debug" / bin_name, base / "release" / bin_name])
    candidates.extend([ROOT / "target/debug" / bin_name, ROOT / "target/release" / bin_name])
    existing = [p for p in candidates if p.is_file()]
    if not existing:
        return None
    return max(existing, key=lambda p: p.stat().st_mtime)


def _check_binary_symbols(
    binary: Path | None,
    *,
    required_symbols: tuple[str, ...] = REQUIRED_SANDBOX_SYMBOLS,
    require_binary: bool = False,
) -> dict:
    if binary is None:
        return {
            "status": "binary_not_built",
            "ok": not require_binary,
            "forbidden_found": [],
            "required_missing": list(required_symbols) if require_binary else [],
        }
    nm = shutil.which("nm")
    if not nm:
        return {
            "status": "nm_unavailable",
            "ok": not require_binary,
            "binary": str(binary),
            "forbidden_found": [],
            "required_missing": [],
        }
    dyn = subprocess.run([nm, "-D", "-u", "-C", str(binary)], capture_output=True, text=True, timeout=30)
    sym = subprocess.run([nm, "-u", "-C", str(binary)], capture_output=True, text=True, timeout=30)
    if dyn.returncode != 0 and sym.returncode != 0:
        return {
            "status": "nm_failed",
            "ok": False,
            "binary": str(binary),
            "error": dyn.stderr.strip(),
            "forbidden_found": [],
            "required_missing": [],
        }
    out = (dyn.stdout if dyn.returncode == 0 else "") + "\n" + (sym.stdout if sym.returncode == 0 else "")
    sym_tokens = _extract_symbol_tokens(out)
    forbidden_found = [pat for pat in FORBIDDEN_SYMBOL_PATTERNS if pat in out]
    forbidden_found.extend(tok for tok in FORBIDDEN_EXACT_SYMBOLS if tok in sym_tokens)
    required_missing = [s for s in required_symbols if s not in sym_tokens]
    return {
        "status": "ok",
        "ok": not forbidden_found and not required_missing,
        "binary": str(binary),
        "forbidden_found": forbidden_found,
        "required_missing": required_missing,
    }


def run_sandbox_cga(*, require_binary: bool = False) -> dict:
    tree_checks = [
        _check_cargo_tree("unidock-reader-worker", []),
        _check_cargo_tree("unidock-reader-worker", ["--all-features"]),
        _check_cargo_tree("unidock-reader-worker", ["--no-default-features"]),
    ]
    render_tree_checks = [
        _check_cargo_tree("unidock-pdf-render-worker", []),
        _check_cargo_tree("unidock-pdf-render-worker", ["--no-default-features"]),
    ]
    binary_check = _check_binary_symbols(
        _find_binary("reader-worker"),
        required_symbols=REQUIRED_SANDBOX_SYMBOLS,
        require_binary=require_binary,
    )
    render_binary_check = _check_binary_symbols(
        _find_binary("pdf-render-worker"),
        required_symbols=("prctl",),
        require_binary=require_binary,
    )
    cga_bin = shutil.which("cargo-cga")
    cga_status = "installed" if cga_bin else "not_installed_offline_fallback"
    ok = (
        all(c["ok"] for c in tree_checks)
        and all(c["ok"] for c in render_tree_checks)
        and bool(binary_check["ok"])
        and bool(render_binary_check["ok"])
    )
    return {
        "schema": "sandbox-cga-audit/1",
        "ok": ok,
        "cargo_cga": cga_status,
        "cargo_tree_checks": tree_checks,
        "render_worker_tree_checks": render_tree_checks,
        "binary_symbols": binary_check,
        "render_worker_symbols": render_binary_check,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit reader-worker and pdf-render-worker isolation.")
    parser.add_argument("--report", default=None)
    parser.add_argument("--require-binary", action="store_true", help="Fail if worker binaries are not built.")
    args = parser.parse_args(argv)
    report = run_sandbox_cga(require_binary=args.require_binary)
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.report:
        out = Path(args.report)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
