#!/usr/bin/env python3
"""Verification & qualification runner for the optional gpu-hybrid profile (vlm-gpu).

Works on BOTH:
  - CPU-only hosts (default): checks vlm-gpu manifest/SHA256SUMS, GPU preflight,
    ToolsConfig ON/OFF toggles, gpu_unavailable fallback (0 hidden paid calls),
    and loopback serve.py probe contract (incl. -Thinking rejection & n-gram guard).
  - Discrete NVIDIA GPU hosts (--live-gpu): requires FS_TOOL_VLM_GPU_ENABLED=true
    (or FS_TOOL_PADDLEOCR_VL_ENABLED=true), checks GET /health == gpu_ready,
    benchmarks pixel-canary crops (outside D15 holdout), records p50/p95 latency
    and VRAM peak, and checks gpu_unavailable degradation.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from adapters.ocr.cascade.cascade import CascadePolicy, CascadeScheme
from adapters.ocr.cascade.hybrid_runner import HybridCascadeExecutor
from adapters.ocr.engines.registry import EngineRequest, default_registry
from adapters.ocr.engines.tools_config import ToolsConfig
from adapters.ocr.engines.vlm_gpu import VlmGpuEngine

ROOT = Path(__file__).resolve().parents[2]
VLM_GPU_DIR = ROOT / "engines/vlm-gpu"


def _load_serve_module():
    path = VLM_GPU_DIR / "serve.py"
    spec = importlib.util.spec_from_file_location("vlm_gpu_serve", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def verify_vlm_gpu_bundle() -> dict[str, Any]:
    """Verify engines/vlm-gpu manifest invariants and SHA256SUMS integrity."""
    manifest_path = VLM_GPU_DIR / "manifest.json"
    sums_path = VLM_GPU_DIR / "SHA256SUMS"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    invariants_ok = (
        manifest.get("engine_id") == "vlm_gpu"
        and manifest.get("enabled_by_default") is False
        and manifest.get("paid_fallback_allowed") is False
        and manifest.get("network_mode") == "none"
    )
    checked = 0
    mismatches: list[str] = []
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        expected, rel = line.split("  ", 1)
        target = VLM_GPU_DIR / rel
        if not target.is_file() or target.is_symlink():
            mismatches.append(f"missing:{rel}")
            continue
        with target.open("rb") as fh:
            actual = hashlib.file_digest(fh, "sha256").hexdigest()
        if actual != expected:
            mismatches.append(f"mismatch:{rel}")
        checked += 1
    return {
        "ok": invariants_ok and checked > 0 and not mismatches,
        "engine_id": manifest.get("engine_id"),
        "checked_files": checked,
        "mismatches": mismatches,
        "invariants_ok": invariants_ok,
    }


def _make_page(text: str) -> tuple[Image.Image, list[dict[str, Any]]]:
    img = Image.new("RGB", (400, 180), "white")
    draw = ImageDraw.Draw(img)
    draw.text((20, 30), "100,00", fill="black")
    draw.text((170, 30), text, fill="black")
    records = [
        {"kind": "word", "id": "w0", "text": "100,00", "confidence": 99.0},
        {"kind": "word", "id": "w1", "text": "???", "confidence": 40.0},
        {
            "kind": "cell",
            "box": [10, 10, 120, 70],
            "rows": [0, 1],
            "columns": [0, 1],
            "confidence": 0.99,
            "readings": {"best": {"text": "100,00", "words": [1]}},
            "layer": "ocr",
        },
        {
            "kind": "cell",
            "box": [155, 10, 360, 70],
            "rows": [0, 1],
            "columns": [1, 2],
            "confidence": 0.40,
            "readings": {"best": {"text": "???", "words": [2]}, "control": {"text": "999"}},
            "layer": "ocr",
        },
    ]
    return img, records


def _percentile(values: list[int], pct: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(pct * len(ordered)) - 1))
    return ordered[idx]


def _post_json(url: str, payload: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
    req = urllib.request.Request(  # noqa: S310  # loopback test URL
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310  # loopback test URL
        return json.loads(resp.read().decode("utf-8"))


def run_probe_loopback_check() -> dict[str, Any]:
    serve_mod = _load_serve_module()
    server = serve_mod.make_server("127.0.0.1", 0, backend="probe", probe_echo=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_port}/v1/ocr"
        health_url = f"http://127.0.0.1:{server.server_port}/health"
        with urllib.request.urlopen(health_url, timeout=5) as resp:  # noqa: S310  # loopback test URL
            health = json.loads(resp.read().decode("utf-8"))
        img, _ = _make_page("PROBE 12,34")
        eng = VlmGpuEngine(gpu_available=True, endpoint=endpoint, enabled=True)
        res = eng.run(EngineRequest("0" * 64, 1, (155, 10, 360, 70), 300, None, img))
        thinking_resp = _post_json(endpoint, {"model": "Qwen/Qwen3-VL-8B-Thinking", "probe_text": "bad"})
        thinking_blocked = thinking_resp.get("status") == "ENGINE_UNAVAILABLE" and "thinking_model_forbidden" in (
            thinking_resp.get("gaps") or []
        )
        loop_text = " ".join(["повтор слово тут да"] * 4)
        loop_resp = _post_json(endpoint, {"probe_text": loop_text})
        loop_blocked = loop_resp.get("status") == "ENGINE_UNAVAILABLE" and "vlm_repetition_loop" in (
            loop_resp.get("gaps") or []
        )
        has_image_sha = bool(res.observations and res.observations[0].get("image_sha"))
        ok = (
            health.get("status") == "gpu_ready"
            and health.get("engine_id") == "vlm_gpu"
            and res.status == "OK"
            and has_image_sha
            and thinking_blocked
            and loop_blocked
        )
        return {
            "ok": ok,
            "health_status": health.get("status"),
            "engine_id": health.get("engine_id"),
            "engine_status": res.status,
            "has_image_sha": has_image_sha,
            "thinking_blocked": thinking_blocked,
            "repetition_loop_blocked": loop_blocked,
        }
    finally:
        server.shutdown()
        server.server_close()


def run_live_gpu(endpoint: str, timeout_s: float, *, engine_id: str, model: str, role: str) -> dict[str, Any]:
    health_url = endpoint.rsplit("/v1/ocr", 1)[0].rstrip("/") + "/health"
    with urllib.request.urlopen(health_url, timeout=timeout_s) as resp:  # noqa: S310  # loopback/configured GPU URL
        health = json.loads(resp.read().decode("utf-8"))
    if health.get("status") != "gpu_ready":
        raise RuntimeError(f"gpu_endpoint_not_ready:{health}")
    eng = VlmGpuEngine(
        gpu_available=True,
        endpoint=endpoint,
        engine_id=engine_id,
        model=model,
        role=role,
        timeout_s=timeout_s,
        enabled=True,
    )
    canaries = ["1234,50 GPU1", "9876,05 GPU2", "4500,00 GPU3"]
    latencies: list[int] = []
    hits = 0
    vram_peaks: list[int] = []
    samples: list[dict[str, Any]] = []
    for idx, label in enumerate(canaries, 1):
        img, _ = _make_page(label)
        crop = img.crop((155, 10, 360, 70))
        started = time.monotonic_ns()
        res = eng.run(EngineRequest(f"{idx:064d}", idx, (155, 10, 360, 70), 300, None, crop))
        wall_ms = (time.monotonic_ns() - started) // 1_000_000
        latencies.append(wall_ms)
        obs = res.observations[0] if res.observations else {}
        text = str(obs.get("text") or "")
        matched = res.status == "OK" and label in text
        if matched:
            hits += 1
        if isinstance(obs.get("vram_peak_mib"), int):
            vram_peaks.append(int(obs["vram_peak_mib"]))
        samples.append(
            {
                "label": label,
                "status": res.status,
                "matched": matched,
                "latency_ms": wall_ms,
                "vram_peak_mib": obs.get("vram_peak_mib"),
            }
        )
    return {
        "ok": hits == len(canaries),
        "health": health,
        "canary_hits": hits,
        "canary_total": len(canaries),
        "p50_ms": _percentile(latencies, 0.5),
        "p95_ms": _percentile(latencies, 0.95),
        "vram_peak_mib": max(vram_peaks) if vram_peaks else None,
        "samples": samples,
    }


def _select_live_switch(cfg: ToolsConfig) -> tuple[str, str, str, str, float]:
    if cfg.vlm_gpu.enabled:
        return (
            "vlm_gpu",
            cfg.vlm_gpu.model or "Qwen/Qwen3-VL-8B-Instruct",
            "l3b_arbiter",
            cfg.vlm_gpu.endpoint or "http://127.0.0.1:8091/v1/ocr",
            cfg.vlm_gpu.timeout_s,
        )
    if cfg.paddleocr_vl.enabled:
        return (
            "paddleocr_vl",
            cfg.paddleocr_vl.model or "PaddlePaddle/PaddleOCR-VL-1.8",
            "l3a_structural",
            cfg.paddleocr_vl.endpoint or "http://127.0.0.1:8092/v1/ocr",
            cfg.paddleocr_vl.timeout_s,
        )
    raise SystemExit(
        "Refused: set FS_TOOL_VLM_GPU_ENABLED=true or FS_TOOL_PADDLEOCR_VL_ENABLED=true (or enable in FS_TOOLS_CONFIG)."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify or qualify optional gpu-hybrid profile (vlm-gpu).")
    parser.add_argument("--live-gpu", action="store_true", help="Run live inference benchmark on a CUDA host.")
    parser.add_argument("--report", default="target/reports/gpu-hybrid-qualification.json")
    args = parser.parse_args(argv)

    cfg = ToolsConfig.from_env()
    bundle = verify_vlm_gpu_bundle()
    preflight = json.loads(subprocess.check_output([str(VLM_GPU_DIR / "check_gpu.sh")], text=True))  # noqa: S603

    img, records = _make_page("777,00 GPUFB")
    fallback_rep = HybridCascadeExecutor().execute_page(
        records,
        page_image=img,
        policy=CascadePolicy(
            scheme=CascadeScheme.GPU_HYBRID,
            threshold=0.85,
            gpu_available=False,
            agent_grant=False,
        ),
        registry=default_registry(gpu_available=False),
        address_base={"source_sha": "c" * 64, "page": 1},
        critic_scores={0: 0.99, 1: 0.40},
    )
    fallback_ok = (
        "gpu_unavailable" in fallback_rep.cascade.gaps
        and fallback_rep.escalations_sent == 0
        and fallback_rep.decisions[0].action == "accept_local"
        and fallback_rep.decisions[1].action == "gap"
        and fallback_rep.decisions[1].reason == "gpu_unavailable"
        and fallback_rep.decisions[1].bundle is not None
    )
    probe = run_probe_loopback_check()

    live_res: dict[str, Any] | None = None
    if args.live_gpu:
        eng_id, model, role, endpoint, timeout_s = _select_live_switch(cfg)
        if not preflight.get("gpu_available"):
            raise SystemExit(f"Refused: host GPU unavailable: {preflight.get('reasons')}")
        live_res = run_live_gpu(endpoint, timeout_s, engine_id=eng_id, model=model, role=role)

    overall_ok = bundle["ok"] and fallback_ok and probe["ok"] and (live_res["ok"] if live_res is not None else True)
    report = {
        "schema": "gpu-hybrid-qualification/1",
        "mode": "live-gpu" if args.live_gpu else "cpu-preflight-and-probe",
        "ok": overall_ok,
        "bundle": bundle,
        "tools_enabled": cfg.summary(),
        "preflight": preflight,
        "fallback": {
            "ok": fallback_ok,
            "gaps": list(fallback_rep.cascade.gaps),
            "escalations_sent": fallback_rep.escalations_sent,
            "hidden_paid_switch": fallback_rep.escalations_sent != 0,
            "bundle_preserved": fallback_rep.decisions[1].bundle is not None,
        },
        "loopback_probe": probe,
        "live_gpu": live_res,
    }
    report_path = ROOT / args.report
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "ok": overall_ok,
                "mode": report["mode"],
                "bundle_ok": bundle["ok"],
                "gpu_status": preflight["status"],
                "fallback_ok": fallback_ok,
                "probe_ok": probe["ok"],
                "live_gpu_ok": live_res["ok"] if live_res else None,
            }
        )
    )
    return 0 if overall_ok else 1


if __name__ == "__main__":
    sys.exit(main())
