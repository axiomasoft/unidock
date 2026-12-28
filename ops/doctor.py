"""Read-only environment, binary, CPU ML/TSR runtime, and fail-closed safety doctor for unidock."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ops.run_store import DiagnosticRunStore
from ops.scale_telemetry import estimate_scale_projection

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "unidock-doctor/1"
SETUP_HINT = "./engines/learning/setup_cpu_env.sh"

KEY_MODULES: tuple[str, ...] = (
    "numpy",
    "scipy",
    "onnxruntime",
    "highspy",
    "lightgbm",
    "openvino",
    "torch",
    "rapidocr_onnxruntime",
    "cv2",
    "PIL",
    "jsonschema",
    "augraphy",
    "albumentations",
    "sklearn",
    "peft",
    "timm",
)

_ML_PROBE_SCRIPT = (
    "import importlib, importlib.metadata as meta, json\n"
    f"mods = {list(KEY_MODULES)!r}\n"
    "versions = {}\n"
    "for m in mods:\n"
    "    try:\n"
    "        mod = importlib.import_module(m)\n"
    "        versions[m] = getattr(mod, '__version__', 'installed')\n"
    "    except Exception:\n"
    "        versions[m] = None\n"
    "installed = {d.metadata['Name']: d.version for d in meta.distributions() if d.metadata.get('Name')}\n"
    "probes = {}\n"
    "try:\n"
    "    import highspy\n"
    "    h = highspy.Highs()\n"
    "    h.setOptionValue('output_flag', False)\n"
    "    x = h.addBinary(name='x')\n"
    "    h.maximize(x)\n"
    "    probes['highspy_milp'] = 'Optimal' in str(h.getModelStatus())\n"
    "except Exception as exc:\n"
    "    probes['highspy_milp'] = False\n"
    "    probes['highspy_error'] = f'{type(exc).__name__}: {exc}'\n"
    "try:\n"
    "    import onnxruntime as ort\n"
    "    probes['ort_providers'] = list(ort.get_available_providers())\n"
    "except Exception:\n"
    "    probes['ort_providers'] = []\n"
    "try:\n"
    "    import openvino as ov\n"
    "    probes['openvino_devices'] = list(ov.Core().available_devices)\n"
    "except Exception:\n"
    "    probes['openvino_devices'] = []\n"
    "try:\n"
    "    import torch\n"
    "    probes['torch_version'] = str(torch.__version__)\n"
    "    probes['torch_cuda_available'] = bool(torch.cuda.is_available())\n"
    "except Exception:\n"
    "    probes['torch_version'] = None\n"
    "    probes['torch_cuda_available'] = False\n"
    "print(json.dumps({'versions': versions, 'installed': installed, 'probes': probes}))\n"
)


def _norm_pkg(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _ver_ok(actual: str | None, expected: str) -> bool:
    if actual is None:
        return False
    return actual == expected or ("+" not in expected and actual == f"{expected}+cpu")


def _verify_sums(base_dir: Path) -> bool:
    base_resolved = base_dir.resolve()
    sums_path = base_dir / "SHA256SUMS"
    if not sums_path.is_file() or sums_path.is_symlink():
        return False
    lines = [ln.strip() for ln in sums_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        return False
    for line in lines:
        if "  " not in line:
            return False
        expected, rel = line.split("  ", 1)
        rel_path = Path(rel)
        if not rel or rel_path.is_absolute() or "\\" in rel or ".." in rel_path.parts:
            return False
        target = base_dir / rel_path
        if not target.is_file() or target.is_symlink():
            return False
        if not target.resolve().is_relative_to(base_resolved):
            return False
        if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
            return False
    return True


def _check_bwrap() -> bool:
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
        return subprocess.run(cmd, capture_output=True, timeout=15, check=False).returncode == 0  # noqa: S603
    except FileNotFoundError:
        return False


def _check_pins(installed_raw: dict[str, str], req_file: Path) -> dict[str, Any]:
    if not req_file.is_file():
        return {"ok": False, "matched": 0, "total": 0, "mismatches": {"__file__": "missing"}}
    installed = {_norm_pkg(k): v for k, v in installed_raw.items()}
    pins: dict[str, str] = {}
    for raw in req_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "==" in line:
            name, ver = line.split("==", 1)
            pins[_norm_pkg(name.strip())] = ver.strip()
    mismatches = {
        pkg: {"expected": ver, "actual": installed.get(pkg)}
        for pkg, ver in sorted(pins.items())
        if not _ver_ok(installed.get(pkg), ver)
    }
    return {
        "ok": bool(pins) and not mismatches,
        "matched": len(pins) - len(mismatches),
        "total": len(pins),
        "mismatches": mismatches,
    }


def _check_toolchain() -> dict[str, Any]:
    tools = {name: shutil.which(name) for name in ("python3", "rustc", "cargo", "docker", "bwrap", "uv", "xdg-open")}
    missing_req = [k for k in ("python3", "rustc", "cargo", "bwrap") if not tools[k]]
    missing_opt = [k for k in ("docker", "uv", "xdg-open") if not tools[k]]
    return {
        "ok": not missing_req,
        "cpu_count": os.cpu_count() or 1,
        "tools": tools,
        "missing_required": missing_req,
        "missing_optional": missing_opt,
    }


def _check_binaries(root: Path) -> dict[str, Any]:
    models_root = Path(os.environ.get("UNIDOCK_MODELS_DIR", str(root / "target/models")))
    alt_tess = models_root / "tess/usr/share/tesseract-ocr/5/tessdata"
    candidates = {
        "reader_worker": [root / "target/debug/reader-worker"],
        "pdf_render_worker": [root / "target/debug/pdf-render-worker"],
        "tesseract": [models_root / "tess/usr/bin/tesseract"],
        "tessdata_rus": [
            models_root / "tesseract/rus-general/e12c65a915945e4c28e237a9b52bc4a8f39a0cec/rus.traineddata",
            models_root / "tess/usr/share/tessdata/best/rus.traineddata",
            alt_tess / "rus.traineddata",
        ],
        "tessdata_eng": [
            models_root / "tesseract/eng-general/e12c65a915945e4c28e237a9b52bc4a8f39a0cec/eng.traineddata",
            models_root / "tess/usr/share/tessdata/best/eng.traineddata",
            alt_tess / "eng.traineddata",
        ],
        "studio_client": [root / "apps/client/target/release/unidock-client"],
    }
    found: dict[str, dict[str, Any]] = {}
    for key, opts in candidates.items():
        hit = next((p for p in opts if p.is_file()), opts[0])
        found[key] = {"ok": hit.is_file(), "path": str(hit)}
    missing_req = [k for k in ("reader_worker", "pdf_render_worker", "tesseract") if not found[k]["ok"]]
    warnings = [k for k in ("tessdata_rus", "tessdata_eng", "studio_client") if not found[k]["ok"]]
    return {"ok": not missing_req, "items": found, "missing_required": missing_req, "warnings": warnings}


def _check_ml_runtime(root: Path, env_dir: Path) -> dict[str, Any]:
    py_bin = env_dir / "bin/python"
    bwrap_ok = _check_bwrap()
    learn_ok = _verify_sums(root / "engines/learning")
    paddle_ok = _verify_sums(root / "engines/paddle-ocr")
    if not py_bin.is_file():
        return {
            "ok": False,
            "env_dir": str(env_dir),
            "present": False,
            "reason": "env_missing",
            "hint": SETUP_HINT,
            "versions": {m: None for m in KEY_MODULES},
            "probes": {},
            "pins": {"ok": False, "matched": 0, "total": 0},
            "bwrap_ok": bwrap_ok,
            "learning_manifests_ok": learn_ok,
            "paddle_manifests_ok": paddle_ok,
        }
    proc = subprocess.run(  # noqa: S603
        [str(py_bin), "-B", "-c", _ML_PROBE_SCRIPT], capture_output=True, text=True, timeout=60, check=False
    )
    if proc.returncode != 0:
        return {
            "ok": False,
            "env_dir": str(env_dir),
            "present": True,
            "reason": f"probe_exit_{proc.returncode}",
            "stderr_tail": proc.stderr.strip()[-400:],
            "hint": SETUP_HINT,
            "versions": {m: None for m in KEY_MODULES},
            "probes": {},
            "pins": {"ok": False, "matched": 0, "total": 0},
            "bwrap_ok": bwrap_ok,
            "learning_manifests_ok": learn_ok,
            "paddle_manifests_ok": paddle_ok,
        }
    payload = json.loads(proc.stdout)
    versions: dict[str, str | None] = payload["versions"]
    probes: dict[str, Any] = payload["probes"]
    missing_mods = [m for m, v in versions.items() if v is None]
    pins = _check_pins(payload["installed"], root / "engines/learning/requirements-cpu.txt")
    ok = not missing_mods and bool(probes.get("highspy_milp")) and pins["ok"] and learn_ok and paddle_ok and bwrap_ok
    return {
        "ok": ok,
        "env_dir": str(env_dir),
        "present": True,
        "missing_modules": missing_mods,
        "versions": versions,
        "probes": probes,
        "pins": pins,
        "learning_manifests_ok": learn_ok,
        "paddle_manifests_ok": paddle_ok,
        "bwrap_ok": bwrap_ok,
        "hint": None if ok else SETUP_HINT,
    }


def _check_data_and_safety(root: Path) -> dict[str, Any]:
    snap_sums = root / "corpus/snapshots/SHA256SUMS"
    snap_count = (
        len([ln for ln in snap_sums.read_text(encoding="utf-8").splitlines() if ln.strip()])
        if snap_sums.is_file()
        else 0
    )
    syn_manifest = root / "learning/cache/synthetic/manifest.json"
    if not syn_manifest.is_file():
        syn_manifest = root / "target/learning/synthetic/manifest.json"
    syn_count = 0
    if syn_manifest.is_file():
        try:
            syn_doc = json.loads(syn_manifest.read_text(encoding="utf-8"))
            syn_count = int(syn_doc.get("count") or len(syn_doc.get("rows") or ()))
        except (ValueError, OSError):
            syn_count = 0
    dev_ok = (root / "learning/cohorts/development/cohort-policy.json").is_file() or (
        root / "target/learning/dev-cohort/cohort-policy.json"
    ).is_file()
    layout_ok = (root / "learning/layout.json").is_file()
    tools_example = root / "deploy/tools.example.json"
    fail_closed_ok = False
    if tools_example.is_file():
        try:
            tc = json.loads(tools_example.read_text(encoding="utf-8"))
            fail_closed_ok = (
                tc.get("agent_grant") is False
                and all(v.get("enabled") is False for v in (tc.get("tools") or {}).values())
                and all(v.get("enabled") is False for v in (tc.get("agents") or {}).values())
                and all(v is False for v in (tc.get("gates") or {}).values())
            )
        except (ValueError, OSError, AttributeError):
            fail_closed_ok = False
    tmp_dir = root / "tmp"
    active_tmp = sorted(p.name for p in tmp_dir.iterdir() if p.is_dir()) if tmp_dir.is_dir() else []
    warnings: list[str] = []
    if syn_count < 5000:
        warnings.append(f"synthetic_crops:{syn_count}<5000")
    if not dev_ok:
        warnings.append("dev_cohort_uninitialized")
    if active_tmp:
        warnings.append(f"tmp_active:{len(active_tmp)}")
    return {
        "ok": snap_count == 71 and fail_closed_ok,
        "snapshots_manifest_count": snap_count,
        "synthetic_count": syn_count,
        "dev_cohort_initialized": dev_ok,
        "learning_layout_ok": layout_ok,
        "tools_example_fail_closed": fail_closed_ok,
        "scratch_clean": not active_tmp,
        "scratch_active": active_tmp,
        "warnings": warnings,
    }


def _check_storage_telemetry(root: Path, run_store_dir: Path | None = None) -> dict[str, Any]:
    target_runs = Path(run_store_dir) if run_store_dir is not None else root / "target/runs"
    run_stats = DiagnosticRunStore(target_runs).summary_stats()
    projection = estimate_scale_projection()
    return {
        "ok": True,
        "retention_policy_default": "keep",
        "pg_bloat_available": False,
        "run_store": run_stats,
        "scale_100k_1m_tiers": len(projection["tiers"]),
        "delivery_table_note": projection["delivery_table_note"],
    }


def run_doctor(
    *,
    root: Path = ROOT,
    env_dir: Path | None = None,
    run_store_dir: Path | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Run all read-only host checks and return a structured `unidock-doctor/1` report."""
    target_env = Path(env_dir) if env_dir is not None else root / "target/learning/env"
    toolchain = _check_toolchain()
    binaries = _check_binaries(root)
    ml_runtime = _check_ml_runtime(root, target_env)
    safety = _check_data_and_safety(root)
    storage_telemetry = _check_storage_telemetry(root, run_store_dir)
    warnings = [*toolchain["missing_optional"], *binaries["warnings"], *safety["warnings"]]
    ok = toolchain["ok"] and binaries["ok"] and ml_runtime["ok"] and safety["ok"] and (not warnings if strict else True)
    return {
        "schema": SCHEMA,
        "ok": ok,
        "strict": strict,
        "warnings": warnings,
        "toolchain": toolchain,
        "binaries": binaries,
        "ml_runtime": ml_runtime,
        "data_and_safety": safety,
        "storage_telemetry": storage_telemetry,
    }


def _format_human(report: dict[str, Any]) -> str:
    tc, bn, ml, ds = report["toolchain"], report["binaries"], report["ml_runtime"], report["data_and_safety"]
    pins, probes = ml.get("pins") or {}, ml.get("probes") or {}
    lines = [
        f"unidock doctor ({SCHEMA}) — {'OK' if report['ok'] else 'FAIL'}",
        f"[toolchain] {'OK' if tc['ok'] else 'FAIL'} | cpus={tc['cpu_count']} missing_req={tc['missing_required']} missing_opt={tc['missing_optional']}",
        f"[binaries]  {'OK' if bn['ok'] else 'FAIL'} | missing_req={bn['missing_required']} warnings={bn['warnings']}",
        f"[ml_env]    {'OK' if ml['ok'] else 'FAIL'} | path={ml['env_dir']} pins={pins.get('matched', 0)}/{pins.get('total', 0)} highspy_milp={probes.get('highspy_milp')} bwrap={ml.get('bwrap_ok')}",
    ]
    if ml.get("present"):
        vers = ", ".join(
            f"{k}={ml['versions'].get(k) or 'MISSING'}"
            for k in (
                "numpy",
                "scipy",
                "onnxruntime",
                "highspy",
                "lightgbm",
                "openvino",
                "torch",
                "rapidocr_onnxruntime",
            )
        )
        lines.append(f"            {vers}")
        lines.append(
            f"            ort={probes.get('ort_providers')} ov={probes.get('openvino_devices')} torch_cuda={probes.get('torch_cuda_available')}"
        )
    if ml.get("hint"):
        lines.append(f"            hint: run {ml['hint']}")
    lines.append(
        f"[safety]    {'OK' if ds['ok'] else 'FAIL'} | snapshots={ds['snapshots_manifest_count']} synthetic={ds['synthetic_count']} dev_cohort={ds['dev_cohort_initialized']} fail_closed={ds['tools_example_fail_closed']} scratch_clean={ds['scratch_clean']}"
    )
    st = report.get("storage_telemetry") or {}
    rs = st.get("run_store") or {}
    lines.append(
        f"[storage]   OK | retention={st.get('retention_policy_default', 'keep')} run_store_runs={rs.get('total_runs', 0)} run_store_bytes={rs.get('total_bytes', 0)} pg_bloat={st.get('pg_bloat_available', False)}"
    )
    if report["warnings"]:
        lines.append(f"[warnings]  {', '.join(report['warnings'])}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ops.doctor", description=__doc__)
    parser.add_argument("--json", action="store_true", help="Emit JSON report")
    parser.add_argument(
        "--env-dir", type=Path, default=None, help="Path to CPU ML/TSR venv (default: target/learning/env)"
    )
    parser.add_argument("--strict", action="store_true", help="Treat warnings as failures")
    args = parser.parse_args(argv)
    report = run_doctor(env_dir=args.env_dir, strict=args.strict)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) if args.json else _format_human(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
