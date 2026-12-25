#!/usr/bin/env bash
set -euo pipefail

# Offline CUDA/VRAM preflight check for vlm-gpu (PaddleOCR-VL-1.6/1.8 + Qwen3-VL-4B/8B-Instruct).
if command -v nvidia-smi >/dev/null 2>&1; then
  VRAM_MIB="$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits | head -n1 | tr -d '[:space:]' || true)"
  GPU_NAME="$(nvidia-smi --query-gpu=name --format=csv,noheader | head -n1 || true)"
  if [[ -n "${VRAM_MIB}" && "${VRAM_MIB}" =~ ^[0-9]+$ && "${VRAM_MIB}" -ge 16384 ]]; then
    printf '{"schema":"vlm-gpu-preflight/1","engine_id":"vlm_gpu","status":"gpu_ready","gpu_available":true,"gpu_name":"%s","vram_mib":%s,"network_mode":"none","reasons":[]}\n' "${GPU_NAME}" "${VRAM_MIB}"
    exit 0
  fi
  printf '{"schema":"vlm-gpu-preflight/1","engine_id":"vlm_gpu","status":"gpu_unavailable","gpu_available":false,"gpu_name":"%s","vram_mib":%s,"network_mode":"none","reasons":["insufficient_vram_or_probe"]}\n' "${GPU_NAME:-unknown}" "${VRAM_MIB:-0}"
  exit 0
fi

printf '{"schema":"vlm-gpu-preflight/1","engine_id":"vlm_gpu","status":"gpu_unavailable","gpu_available":false,"gpu_name":null,"vram_mib":0,"network_mode":"none","reasons":["nvidia_smi_missing"]}\n'
