"""Pre-deployment readiness validator for CPU-only host integration (zero extensions/tools deps)."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.wire import encode

ROOT = Path(__file__).resolve().parents[1]
_MAX_INPUT_BYTES = 12 << 20
_VALID_POLICY_MODES = frozenset({"strict_allowlist", "host_direct_and_allowlist", "host_validated_origins"})


def _is_valid_id(value: str) -> bool:
    return (1 <= len(value) <= 160) and all(ch.isascii() and (ch.isalnum() or ch in "_-") for ch in value)


def _parse_env_file(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        env[k.strip()] = v.strip()
    return env


def _check_peers(env: Mapping[str, str]) -> dict[str, Any]:
    parsed: dict[str, tuple[int, int, str]] = {}
    for key, default in (("FS_LOCAL", "11001:33:local"), ("FS_HOST", "11002:33:host")):
        raw = env.get(key, default).strip()
        parts = raw.split(":")
        if len(parts) != 3:
            return {"name": "peers", "ok": False, "detail": f"invalid_{key}_format"}
        try:
            uid, gid = int(parts[0]), int(parts[1])
        except ValueError:
            return {"name": "peers", "ok": False, "detail": f"non_numeric_{key}"}
        src = parts[2]
        if uid < 1000 or gid <= 0 or not _is_valid_id(src):
            return {"name": "peers", "ok": False, "detail": f"unsafe_binding_{key}:{raw}"}
        parsed[key] = (uid, gid, src)
    l_uid, _, l_src = parsed["FS_LOCAL"]
    h_uid, _, h_src = parsed["FS_HOST"]
    if l_uid == h_uid or l_src == h_src:
        return {"name": "peers", "ok": False, "detail": "duplicate_local_host_uid_or_source"}
    return {"name": "peers", "ok": True, "detail": f"{l_src}({l_uid})/{h_src}({h_uid})"}


def _check_policy(env: Mapping[str, str]) -> dict[str, Any]:
    mode = env.get("FS_POLICY_MODE", "strict_allowlist").strip()
    if mode not in _VALID_POLICY_MODES:
        return {"name": "policy", "ok": False, "detail": f"invalid_policy_mode:{mode}"}
    raw_acls = env.get("FS_ALLOWED_ACLS", '["acl"]').strip()
    try:
        acls = json.loads(raw_acls)
    except json.JSONDecodeError as exc:
        return {"name": "policy", "ok": False, "detail": f"invalid_allowed_acls_json:{exc}"}
    if not isinstance(acls, list) or not acls:
        return {"name": "policy", "ok": False, "detail": "empty_allowed_acls"}
    for pat in acls:
        if not isinstance(pat, str) or pat == "*":
            return {"name": "policy", "ok": False, "detail": f"unsafe_acl:{pat!r}"}
        prefix = pat[:-1] if pat.endswith("*") else pat
        if "*" in prefix or not _is_valid_id(prefix):
            return {"name": "policy", "ok": False, "detail": f"invalid_acl_pattern:{pat!r}"}
    return {"name": "policy", "ok": True, "detail": f"mode={mode},acls={len(acls)}"}


def _check_runtime_cpu_only(env: Mapping[str, str]) -> dict[str, Any]:
    for gpu_var in ("FS_GPU_ENABLED", "FS_TOOL_VLLM_ENABLED", "FS_TOOL_DEEPSEEK_OCR_ENABLED"):
        if env.get(gpu_var, "false").strip().lower() in ("1", "true", "yes"):
            return {"name": "runtime_cpu_only", "ok": False, "detail": f"gpu_flag_enabled:{gpu_var}"}
    if env.get("FS_GPU_ENGINE", "none").strip().lower() not in ("", "none"):
        return {"name": "runtime_cpu_only", "ok": False, "detail": f"gpu_engine_set:{env.get('FS_GPU_ENGINE')}"}
    raw_rt = env.get("FS_RUNTIME", "").strip()
    if not raw_rt:
        return {"name": "runtime_cpu_only", "ok": True, "detail": "default_cpu_only"}
    try:
        rt = json.loads(raw_rt)
    except json.JSONDecodeError as exc:
        return {"name": "runtime_cpu_only", "ok": False, "detail": f"invalid_fs_runtime_json:{exc}"}
    if not isinstance(rt, dict):
        return {"name": "runtime_cpu_only", "ok": False, "detail": "fs_runtime_not_object"}
    syn = rt.get("synthesis")
    if isinstance(syn, dict):
        if syn.get("cascade_scheme") == "gpu-hybrid":
            return {"name": "runtime_cpu_only", "ok": False, "detail": "cascade_scheme_gpu_hybrid_forbidden"}
        for flag in ("vlm_gpu_enabled", "paddleocr_vl_enabled", "deepseek_ocr_enabled"):
            if syn.get(flag) is True:
                return {"name": "runtime_cpu_only", "ok": False, "detail": f"synthesis_{flag}_true"}
        max_bytes = syn.get("max_input_bytes")
        if max_bytes is not None and (not isinstance(max_bytes, int) or not (1024 <= max_bytes <= _MAX_INPUT_BYTES)):
            return {"name": "runtime_cpu_only", "ok": False, "detail": f"invalid_max_input_bytes:{max_bytes}"}
    return {"name": "runtime_cpu_only", "ok": True, "detail": "verified_cpu_only"}


def _verify_manifest(manifest_path: Path, base_dir: Path, *, name: str) -> dict[str, Any]:
    if not manifest_path.is_file():
        return {"name": name, "ok": False, "detail": f"missing:{manifest_path.relative_to(ROOT)}"}
    lines = [ln.strip() for ln in manifest_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    for line in lines:
        expected, rel = line.split(None, 1)
        target = base_dir / rel
        if not target.is_file() or target.is_symlink():
            return {"name": name, "ok": False, "detail": f"missing_file:{rel}"}
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != expected:
            return {"name": name, "ok": False, "detail": f"sha_mismatch:{rel}"}
    return {"name": name, "ok": True, "detail": f"{len(lines)}_files_ok"}


def _check_models(
    registry_root: Path | None,
    *,
    require_models: bool,
    allow_synthetic_shadow: bool,
    allow_model_silver_shadow: bool,
) -> dict[str, Any]:
    if registry_root is None:
        default_ws = ROOT / "learning/workspace"
        if (default_ws / "state.json").is_file():
            registry_root = default_ws
        elif require_models:
            return {"name": "local_models", "ok": False, "detail": "registry_root_missing"}
        else:
            return {"name": "local_models", "ok": True, "detail": "skipped_no_workspace"}
    from adapters.ocr.engines.model_loader import ModelBundleLoader, ModelLoadError, ModelLoadPolicy
    from adapters.ocr.service.model_runtime import model_fingerprint

    try:
        policy = ModelLoadPolicy(
            allow_synthetic_shadow=allow_synthetic_shadow,
            allow_model_silver_shadow=allow_model_silver_shadow,
            resolve_rollout_active=True,
            require_non_empty_catalog=True,
        )
        bundle = ModelBundleLoader(registry_root, policy=policy).load_bundle()
    except ModelLoadError as exc:
        return {"name": "local_models", "ok": False, "detail": str(exc)}
    if not bundle.artifact_shas:
        return {"name": "local_models", "ok": False, "detail": "missing_ocr_artifacts"}
    detail_parts = [f"epoch={bundle.catalog_epoch}", f"artifacts={len(bundle.artifact_shas)}"]
    if bundle.critic_v2 is not None:
        from PIL import Image

        img = Image.new("RGB", (96, 32), (255, 255, 255))
        t0 = time.monotonic()
        pred = bundle.critic_v2.predict(img, y1="100", y2="100", ctc_stats={"mean_confidence": 0.9})
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        if not math.isfinite(pred.p_err) or not math.isfinite(pred.confidence) or elapsed_ms >= 50.0:
            return {"name": "local_models", "ok": False, "detail": f"critic_smoke_failed:{elapsed_ms:.2f}ms"}
        detail_parts.append(f"critic_ms={elapsed_ms:.2f}")
    return {
        "name": "local_models",
        "ok": True,
        "detail": ",".join(detail_parts),
        "model_sha": model_fingerprint(bundle),
    }


def _check_socket(socket_path: str | None) -> dict[str, Any] | None:
    if not socket_path:
        return None
    from adapters.host.sdk.unix_transport import UnixSocketTransport

    try:
        res = UnixSocketTransport(socket_path, timeout_s=5.0).health_check()
    except Exception as exc:
        return {"name": "ipc_socket", "ok": False, "detail": str(exc)}
    return {"name": "ipc_socket", "ok": bool(res.get("ok")), "detail": f"epoch={res.get('epoch')}"}


def run_preflight(
    *,
    env_file: Path | None = None,
    env_override: Mapping[str, str] | None = None,
    registry_root: Path | None = None,
    socket_path: str | None = None,
    require_models: bool = False,
    allow_synthetic_shadow: bool = False,
    allow_model_silver_shadow: bool = False,
) -> dict[str, Any]:
    env: dict[str, str] = dict(os.environ)
    if env_file is not None:
        env.update(_parse_env_file(env_file))
    if env_override is not None:
        env.update(env_override)
    checks = [
        _check_peers(env),
        _check_policy(env),
        _check_runtime_cpu_only(env),
        _verify_manifest(ROOT / "schemas/SHA256SUMS", ROOT, name="schemas_sha256"),
        _verify_manifest(ROOT / "migrations/pg19/SHA256SUMS", ROOT / "migrations/pg19", name="migrations_sha256"),
        _verify_manifest(ROOT / "engines/ocr/method.lock", ROOT, name="ocr_method_lock"),
        _check_models(
            registry_root,
            require_models=require_models,
            allow_synthetic_shadow=allow_synthetic_shadow,
            allow_model_silver_shadow=allow_model_silver_shadow,
        ),
    ]
    sock_check = _check_socket(socket_path)
    if sock_check is not None:
        checks.append(sock_check)
    return {"ready": all(c["ok"] for c in checks), "checks": checks}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Pre-deployment CPU-only readiness validator for unidock.")
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument("--registry-root", type=Path, default=None)
    parser.add_argument("--socket", default=None)
    parser.add_argument("--require-models", action="store_true")
    parser.add_argument("--allow-synthetic-shadow", action="store_true")
    parser.add_argument("--allow-model-silver-shadow", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    report = run_preflight(
        env_file=args.env_file,
        registry_root=args.registry_root,
        socket_path=args.socket,
        require_models=bool(args.require_models),
        allow_synthetic_shadow=bool(args.allow_synthetic_shadow),
        allow_model_silver_shadow=bool(args.allow_model_silver_shadow),
    )
    sys.stdout.buffer.write(encode(report) + b"\n")
    return 0 if report["ready"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
