#!/usr/bin/env bash
# Offline preflight for optional DeepSeek-OCR-2 GPU profile (zero network calls).
set -euo pipefail

require_gpu=0
if [[ "${1:-}" == "--require-gpu" ]]; then
    require_gpu=1
fi

python3 -B - "$require_gpu" <<'PY'
import json
import re
import shutil
import subprocess
import sys

require_gpu = sys.argv[1] == "1"

requirements = {
    "gpu_vendor": "nvidia",
    "cuda_min": "12.1",
    "compute_capability_min": "8.0",
    "min_vram_mib": 16384,
    "recommended_vram_mib": 24576,
    "docker_runtime": "nvidia",
}


def cmd_out(argv: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=10)
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""


def detect_host_gpu() -> list[str]:
    if not shutil.which("lspci"):
        return []
    rc, out = cmd_out(["lspci"])
    if rc != 0:
        return []
    return [
        line.strip()
        for line in out.splitlines()
        if re.search(r"\b(vga|3d|display)\b", line, re.I)
    ]


def parse_ver(raw: str) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", raw)[:2]]
    return tuple(nums + [0] * (2 - len(nums)))


def check_docker_nvidia() -> bool:
    if not shutil.which("docker"):
        return False
    rc, out = cmd_out(["docker", "info", "--format", "{{json .Runtimes}}"])
    if rc != 0 or not out:
        return False
    try:
        runtimes = json.loads(out)
    except json.JSONDecodeError:
        return False
    return isinstance(runtimes, dict) and "nvidia" in runtimes


host_gpu = detect_host_gpu()
nvidia_smi = shutil.which("nvidia-smi")
docker_nvidia = check_docker_nvidia()
reasons: list[str] = []
devices: list[dict] = []
cuda_version: str | None = None

if not nvidia_smi:
    reasons.append("nvidia_smi_not_found")
else:
    rc, smi_out = cmd_out(
        [nvidia_smi, "--query-gpu=name,memory.total,compute_cap", "--format=csv,noheader,nounits"]
    )
    if rc != 0 or not smi_out:
        reasons.append("nvidia_smi_failed")
    else:
        for line in smi_out.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 3:
                continue
            try:
                vram_mib = int(float(parts[1]))
            except ValueError:
                vram_mib = 0
            cap = parts[2]
            devices.append({"name": parts[0], "vram_mib": vram_mib, "compute_cap": cap})
        if not devices:
            reasons.append("no_nvidia_gpu_detected")
        else:
            best = max(devices, key=lambda d: d["vram_mib"])
            if best["vram_mib"] < requirements["min_vram_mib"]:
                reasons.append(f"insufficient_vram:{best['vram_mib']}<{requirements['min_vram_mib']}")
            if parse_ver(best["compute_cap"]) < parse_ver(requirements["compute_capability_min"]):
                reasons.append(
                    f"compute_capability_too_low:{best['compute_cap']}<{requirements['compute_capability_min']}"
                )
    _, header_out = cmd_out([nvidia_smi])
    m = re.search(r"CUDA Version:\s*([0-9]+\.[0-9]+)", header_out)
    if m:
        cuda_version = m.group(1)
        if parse_ver(cuda_version) < parse_ver(requirements["cuda_min"]):
            reasons.append(f"cuda_too_old:{cuda_version}<{requirements['cuda_min']}")
    else:
        reasons.append("cuda_version_unknown")

if not docker_nvidia:
    reasons.append("docker_nvidia_runtime_missing")

gpu_available = len(reasons) == 0
payload = {
    "schema": "gpu-preflight/1",
    "engine_id": "deepseek_ocr_2",
    "status": "gpu_ready" if gpu_available else "gpu_unavailable",
    "gpu_available": gpu_available,
    "reasons": reasons,
    "host_gpu": host_gpu,
    "nvidia_devices": devices,
    "cuda_version": cuda_version,
    "docker_nvidia_runtime": docker_nvidia,
    "requirements": requirements,
    "paid_fallback_allowed": False,
}
print(json.dumps(payload, ensure_ascii=False))
if require_gpu and not gpu_available:
    sys.exit(2)
PY
