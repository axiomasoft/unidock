"""Static isolation and call-graph audit for reader-worker and pdf-render-worker."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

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
    "postgres",
    "tokio-postgres",
    "rusqlite",
    "diesel",
    "ureq",
    "curl",
    "curl-sys",
    "openssl",
    "openssl-sys",
    "rustls",
    "native-tls",
    "mio",
    "async-std",
    "smol",
    "socket2",
    "tonic",
    "axum",
    "poppler",
    "fontconfig",
    "unidock-cli",
)
FORBIDDEN_SYMBOL_PATTERNS = (
    "std::process::Command",
    "std::net::TcpStream",
    "std::net::UdpSocket",
    "std::net::TcpListener",
)
FORBIDDEN_EXACT_SYMBOLS = (
    "posix_fallocate",
    "execve",
    "execvp",
    "execvpe",
    "posix_spawn",
    "posix_spawnp",
    "fork",
    "vfork",
    "system",
    "popen",
    "socket",
    "connect",
    "bind",
    "listen",
    "accept",
    "accept4",
    "sendto",
    "recvfrom",
    "getaddrinfo",
)
FORBIDDEN_SHARED_LIBS = (
    "libssl",
    "libcurl",
    "libpq",
    "libpoppler",
    "libfontconfig",
)
REQUIRED_SANDBOX_SYMBOLS = ("memfd_create", "fallocate", "prctl")
_DT_NEEDED_RE = re.compile(r"\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]")


def _extract_symbol_tokens(nm_output: str) -> set[str]:
    tokens: set[str] = set()
    for line in nm_output.splitlines():
        parts = line.split()
        if not parts:
            continue
        base = parts[-1].split("@", 1)[0]
        tokens.add(base)
    return tokens


def _parse_dt_needed(readelf_output: str) -> list[str]:
    return sorted(set(_DT_NEEDED_RE.findall(readelf_output)))


def _find_forbidden_shared_libs(needed: list[str]) -> list[str]:
    return [lib for lib in needed if any(bad in lib for bad in FORBIDDEN_SHARED_LIBS)]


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
    res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=60)  # noqa: S603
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


def _find_binary(bin_name: str, *, profile: str = "auto") -> Path | None:
    profiles = ("debug", "release") if profile == "auto" else (profile,)
    candidates: list[Path] = []
    target_dir = os.environ.get("CARGO_TARGET_DIR")
    if target_dir:
        base = Path(target_dir)
        candidates.extend(base / prof / bin_name for prof in profiles)
    candidates.extend(ROOT / "target" / prof / bin_name for prof in profiles)
    existing = [p for p in candidates if p.is_file()]
    if not existing:
        return None
    if profile == "auto":
        return max(existing, key=lambda p: p.stat().st_mtime)
    return existing[0]


def _check_shared_libs(binary: Path, *, require_binary: bool = False) -> dict:
    readelf = shutil.which("readelf")
    if not readelf:
        return {
            "status": "readelf_unavailable",
            "ok": not require_binary,
            "needed_libs": [],
            "forbidden_libs": [],
        }
    res = subprocess.run([readelf, "-d", str(binary)], capture_output=True, text=True, timeout=30)  # noqa: S603
    if res.returncode != 0:
        return {
            "status": "readelf_failed",
            "ok": False,
            "error": res.stderr.strip(),
            "needed_libs": [],
            "forbidden_libs": [],
        }
    needed = _parse_dt_needed(res.stdout)
    forbidden_libs = _find_forbidden_shared_libs(needed)
    return {
        "status": "ok",
        "ok": not forbidden_libs,
        "needed_libs": needed,
        "forbidden_libs": forbidden_libs,
    }


def _scan_nm_outputs(
    undefined_out: str,
    defined_out: str,
    *,
    required_symbols: tuple[str, ...],
) -> tuple[list[str], list[str]]:
    undef_tokens = _extract_symbol_tokens(undefined_out)
    forbidden_found: list[str] = []
    for pat in FORBIDDEN_SYMBOL_PATTERNS:
        if pat in defined_out or pat in undefined_out:
            forbidden_found.append(pat)
    forbidden_found.extend(tok for tok in FORBIDDEN_EXACT_SYMBOLS if tok in undef_tokens)
    required_missing = [sym for sym in required_symbols if sym not in undef_tokens]
    return forbidden_found, required_missing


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
            "needed_libs": [],
            "forbidden_libs": [],
        }
    nm = shutil.which("nm")
    if not nm:
        return {
            "status": "nm_unavailable",
            "ok": not require_binary,
            "binary": str(binary),
            "forbidden_found": [],
            "required_missing": [],
            "needed_libs": [],
            "forbidden_libs": [],
        }
    dyn_u = subprocess.run([nm, "-D", "-u", "-C", str(binary)], capture_output=True, text=True, timeout=30)  # noqa: S603
    sym_u = subprocess.run([nm, "-u", "-C", str(binary)], capture_output=True, text=True, timeout=30)  # noqa: S603
    if dyn_u.returncode != 0 and sym_u.returncode != 0:
        return {
            "status": "nm_failed",
            "ok": False,
            "binary": str(binary),
            "error": dyn_u.stderr.strip(),
            "forbidden_found": [],
            "required_missing": [],
            "needed_libs": [],
            "forbidden_libs": [],
        }
    # Statically linked Rust stdlib items (e.g. std::process::Command, std::net::*) are DEFINED
    # symbols, never undefined imports. Inspect both full and dynamic defined symbol tables.
    def_sym = subprocess.run([nm, "-C", "--defined-only", str(binary)], capture_output=True, text=True, timeout=30)  # noqa: S603
    def_dyn = subprocess.run(  # noqa: S603
        [nm, "-D", "-C", "--defined-only", str(binary)], capture_output=True, text=True, timeout=30
    )
    undef_out = (dyn_u.stdout if dyn_u.returncode == 0 else "") + "\n" + (sym_u.stdout if sym_u.returncode == 0 else "")
    defined_out = (
        (def_sym.stdout if def_sym.returncode == 0 else "") + "\n" + (def_dyn.stdout if def_dyn.returncode == 0 else "")
    )
    forbidden_found, required_missing = _scan_nm_outputs(undef_out, defined_out, required_symbols=required_symbols)
    libs = _check_shared_libs(binary, require_binary=require_binary)
    return {
        "status": "ok" if libs["ok"] else libs["status"],
        "ok": not forbidden_found and not required_missing and bool(libs["ok"]),
        "binary": str(binary),
        "defined_symtab_scanned": def_sym.returncode == 0,
        "forbidden_found": forbidden_found,
        "required_missing": required_missing,
        "needed_libs": libs["needed_libs"],
        "forbidden_libs": libs["forbidden_libs"],
    }


def run_sandbox_cga(*, require_binary: bool = False, profile: str = "auto") -> dict:
    tree_checks = [
        _check_cargo_tree("unidock-reader-worker", []),
        _check_cargo_tree("unidock-reader-worker", ["--all-features"]),
        _check_cargo_tree("unidock-reader-worker", ["--no-default-features"]),
    ]
    render_tree_checks = [
        _check_cargo_tree("unidock-pdf-render-worker", []),
        _check_cargo_tree("unidock-pdf-render-worker", ["--all-features"]),
        _check_cargo_tree("unidock-pdf-render-worker", ["--no-default-features"]),
    ]
    binary_check = _check_binary_symbols(
        _find_binary("reader-worker", profile=profile),
        required_symbols=REQUIRED_SANDBOX_SYMBOLS,
        require_binary=require_binary,
    )
    render_binary_check = _check_binary_symbols(
        _find_binary("pdf-render-worker", profile=profile),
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
        "profile": profile,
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
    parser.add_argument(
        "--profile",
        choices=("auto", "debug", "release"),
        default="auto",
        help="Target profile to inspect (default: auto newest).",
    )
    args = parser.parse_args(argv)
    report = run_sandbox_cga(require_binary=args.require_binary, profile=args.profile)
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.report:
        out = Path(args.report)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
