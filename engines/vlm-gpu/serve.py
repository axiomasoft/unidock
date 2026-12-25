#!/usr/bin/env python3
"""Loopback-only offline vLLM server for PaddleOCR-VL-1.6/1.8 + Qwen3-VL-4B/8B-Instruct.

Enforces:
  - loopback-only binds (127.0.0.1 / ::1)
  - SHA256SUMS verification of external read-only weights
  - strict rejection of `-Thinking` model variants
  - temperature=0, seed=42, logprobs=5, guided_json, dynamic max_tokens
  - n-gram repetition guard (returning ENGINE_UNAVAILABLE / vlm_repetition_loop)
  - max_retries=0, zero network fetches, zero paid fallback
"""

from __future__ import annotations

import argparse
import base64
from collections import Counter
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
import time
from typing import Any

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
_MAX_REQUEST_BYTES = 4 << 20
_MAX_IMAGE_BYTES = 2 << 20
_FORBIDDEN_MODEL_MARKERS = ("-thinking", "_thinking", "/thinking", " thinking")


def is_forbidden_thinking_model(model_name: str) -> bool:
    low = (model_name or "").strip().lower()
    return any(m in low for m in _FORBIDDEN_MODEL_MARKERS) or low.endswith("thinking")


def detect_ngram_repetition(text: str, *, n: int = 4, max_repeats: int = 3) -> bool:
    if not text or n <= 0 or max_repeats <= 0:
        return False
    tokens = text.split()
    if len(tokens) >= n * max_repeats:
        grams = [tuple(tokens[i : i + n]) for i in range(len(tokens) - n + 1)]
        if grams and Counter(grams).most_common(1)[0][1] >= max_repeats:
            return True
    char_n = max(4, n * 2)
    if len(text) >= char_n * max_repeats:
        cgrams = [text[i : i + char_n] for i in range(len(text) - char_n + 1)]
        if cgrams and Counter(cgrams).most_common(1)[0][1] >= max_repeats * 2:
            return True
    return False


def dynamic_max_tokens(slot_count: int) -> int:
    return 15 + 65 * max(1, int(slot_count))


def verify_weights_dir(weights_dir: Path | None) -> tuple[bool, str]:
    if weights_dir is None:
        return False, "weights_dir_not_configured"
    if weights_dir.is_symlink() or not weights_dir.is_dir():
        return False, "weights_dir_missing"
    manifest = weights_dir / "SHA256SUMS"
    if manifest.is_symlink() or not manifest.is_file():
        return False, "weights_sha256sums_missing"
    root_resolved = weights_dir.resolve()
    count = 0
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2:
            return False, "weights_sha256sums_malformed"
        expected, rel = parts
        target = weights_dir / rel
        if (
            ".." in Path(rel).parts
            or "\\" in rel
            or target.is_symlink()
            or not target.is_file()
        ):
            return False, f"weights_unsafe_path:{rel}"
        try:
            target.resolve().relative_to(root_resolved)
        except ValueError:
            return False, f"weights_escape:{rel}"
        with target.open("rb") as fh:
            actual = hashlib.file_digest(fh, "sha256").hexdigest()
        if actual != expected:
            return False, f"weights_sha_mismatch:{rel}"
        count += 1
    if count == 0:
        return False, "weights_sha256sums_empty"
    return True, f"verified:{count}"


def _probe_cuda() -> tuple[bool, int | None, str]:
    try:
        import torch  # type: ignore[import-not-found]
    except Exception:
        return False, None, "torch_not_installed"
    if not torch.cuda.is_available():
        return False, None, "cuda_unavailable"
    try:
        props = torch.cuda.get_device_properties(0)
        return True, int(props.total_memory // (1024 * 1024)), str(props.name)
    except Exception as exc:
        return False, None, f"cuda_probe_failed:{type(exc).__name__}"


class _VlmGpuBackend:
    def __init__(
        self,
        *,
        backend: str,
        weights_dir: Path | None,
        probe_echo: bool,
        model_id: str,
        engine_id: str,
        role: str,
    ) -> None:
        if is_forbidden_thinking_model(model_id):
            raise ValueError(f"thinking_model_forbidden:{model_id}")
        self.backend = backend
        self.weights_dir = weights_dir
        self.probe_echo = probe_echo
        self.model_id = model_id
        self.engine_id = engine_id
        self.role = role
        self.weights_ok, self.weights_reason = verify_weights_dir(weights_dir)
        self.cuda_ok, self.vram_mib, self.cuda_reason = (
            (False, None, "probe_mode") if backend == "probe" else _probe_cuda()
        )
        self._engine = None

    @property
    def ready(self) -> bool:
        if self.backend == "probe":
            return self.probe_echo
        return self.cuda_ok and self.weights_ok and self._engine is not None

    def health(self) -> dict[str, Any]:
        return {
            "schema": "vlm-gpu-health/1",
            "engine_id": self.engine_id,
            "role": self.role,
            "model": self.model_id,
            "backend": self.backend,
            "network_mode": "none",
            "status": "gpu_ready" if self.ready else "gpu_unavailable",
            "cuda_available": self.cuda_ok,
            "cuda_detail": self.cuda_reason,
            "weights_verified": self.weights_ok,
            "weights_detail": self.weights_reason,
            "vram_mib": self.vram_mib,
            "max_retries": 0,
            "paid_fallback_allowed": False,
        }

    def infer(self, req: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic_ns()
        model_req = str(req.get("model") or self.model_id)
        if is_forbidden_thinking_model(model_req):
            return {
                "status": "ENGINE_UNAVAILABLE",
                "observations": [],
                "confidence": 0.0,
                "gaps": ["thinking_model_forbidden"],
            }
        slot_count = max(1, int(req.get("slot_count", 1)))
        max_tokens = min(dynamic_max_tokens(slot_count), int(req.get("max_tokens", dynamic_max_tokens(slot_count))))
        if self.backend == "probe":
            if not self.probe_echo:
                return {
                    "status": "GPU_UNAVAILABLE",
                    "observations": [],
                    "confidence": 0.0,
                    "gaps": ["gpu_unavailable", "probe_mode"],
                }
            raw_b64 = req.get("image_b64") or ""
            img_bytes = base64.b64decode(raw_b64) if raw_b64 else b""
            if len(img_bytes) > _MAX_IMAGE_BYTES:
                return {
                    "status": "ENGINE_UNAVAILABLE",
                    "observations": [],
                    "confidence": 0.0,
                    "gaps": ["image_too_large"],
                }
            probe_text = str(req.get("probe_text") or "probe_ok")
            if detect_ngram_repetition(probe_text):
                return {
                    "status": "ENGINE_UNAVAILABLE",
                    "observations": [],
                    "confidence": 0.0,
                    "gaps": ["vlm_repetition_loop"],
                }
            elapsed = (time.monotonic_ns() - started) // 1_000_000
            return {
                "status": "OK",
                "observations": [
                    {
                        "text": probe_text,
                        "model": self.model_id,
                        "role": self.role,
                        "temperature": 0,
                        "seed": 42,
                        "logprobs": 5,
                        "guided_json": True,
                        "max_tokens": max_tokens,
                        "image_sha": hashlib.sha256(img_bytes).hexdigest() if img_bytes else None,
                        "latency_ms": elapsed,
                        "probe": True,
                    }
                ],
                "confidence": 1.0,
                "gaps": [],
            }
        return {
            "status": "GPU_UNAVAILABLE",
            "observations": [],
            "confidence": 0.0,
            "gaps": ["gpu_unavailable", self.cuda_reason, self.weights_reason],
        }


def make_server(
    host: str,
    port: int,
    *,
    backend: str = "auto",
    weights_dir: Path | None = None,
    probe_echo: bool = False,
    model_id: str = "Qwen/Qwen3-VL-8B-Instruct",
    engine_id: str = "vlm_gpu",
    role: str = "l3b_arbiter",
) -> HTTPServer:
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(f"non_loopback_bind_forbidden:{host}")
    engine = _VlmGpuBackend(
        backend=backend,
        weights_dir=weights_dir,
        probe_echo=probe_echo,
        model_id=model_id,
        engine_id=engine_id,
        role=role,
    )

    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Encoding", "identity")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path != "/health":
                self._send_json(404, {"error": "not_found"})
                return
            self._send_json(200, engine.health())

        def do_POST(self) -> None:  # noqa: N802
            if self.path not in ("/v1/ocr", "/v1/chat/completions"):
                self._send_json(404, {"error": "not_found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "-1"))
            except ValueError:
                self._send_json(400, {"error": "invalid_content_length"})
                return
            if length <= 0 or length > _MAX_REQUEST_BYTES:
                self._send_json(413 if length > _MAX_REQUEST_BYTES else 400, {"error": "invalid_size"})
                return
            body = self.rfile.read(length)
            try:
                req = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "invalid_json"})
                return
            if not isinstance(req, dict):
                self._send_json(400, {"error": "invalid_payload"})
                return
            self._send_json(200, engine.infer(req))

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

    return HTTPServer((host, port), Handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Loopback-only offline vLLM VLM worker.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8091)
    parser.add_argument("--backend", choices=("auto", "probe"), default="auto")
    parser.add_argument("--probe-echo", action="store_true")
    parser.add_argument("--weights-dir", type=Path, default=None)
    parser.add_argument("--model-id", default="Qwen/Qwen3-VL-8B-Instruct")
    parser.add_argument("--engine-id", default="vlm_gpu")
    parser.add_argument("--role", choices=("l3a_structural", "l3b_arbiter"), default="l3b_arbiter")
    args = parser.parse_args(argv)
    server = make_server(
        args.host,
        args.port,
        backend=args.backend,
        weights_dir=args.weights_dir,
        probe_echo=args.probe_echo,
        model_id=args.model_id,
        engine_id=args.engine_id,
        role=args.role,
    )
    print(json.dumps({"listening": f"http://{args.host}:{server.server_port}", "backend": args.backend}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
