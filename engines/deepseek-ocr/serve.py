#!/usr/bin/env python3
"""Loopback-only HTTP server for optional DeepSeek-OCR-2 GPU VLM engine.

Matches adapters.ocr.engines.registry.DeepSeekGpuEngine._call_endpoint contract:
  GET  /health -> {"status": "gpu_ready"|"gpu_unavailable", ...}
  POST /v1/ocr -> {"status": "OK"|"GPU_UNAVAILABLE"|"ENGINE_UNAVAILABLE", ...}

Strictly refuses non-loopback binds and fails closed if CUDA or SHA256SUMS-verified
external weights are unavailable. Never performs network fetches or paid fallbacks.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
_MAX_REQUEST_BYTES = 4 << 20
_MAX_IMAGE_BYTES = 2 << 20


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
        if "/" in rel and ".." in Path(rel).parts or "\\" in rel or target.is_symlink() or not target.is_file():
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


class _GpuBackend:
    def __init__(
        self,
        *,
        backend: str,
        weights_dir: Path | None,
        probe_echo: bool,
        model_id: str,
    ) -> None:
        self.backend = backend
        self.weights_dir = weights_dir
        self.probe_echo = probe_echo
        self.model_id = model_id
        self.weights_ok, self.weights_reason = verify_weights_dir(weights_dir)
        self.cuda_ok, self.vram_mib, self.cuda_reason = (
            (False, None, "probe_mode") if backend == "probe" else _probe_cuda()
        )
        self._model = None
        self._tokenizer = None
        if backend == "auto" and self.cuda_ok and self.weights_ok:
            self._load_offline_model()

    def _load_offline_model(self) -> None:
        if self.weights_dir is None:
            raise ValueError("weights_dir is required to load offline model")
        try:
            from transformers import AutoModel, AutoTokenizer  # type: ignore[import-not-found]

            self._tokenizer = AutoTokenizer.from_pretrained(
                str(self.weights_dir),
                local_files_only=True,
                trust_remote_code=False,
            )
            self._model = AutoModel.from_pretrained(
                str(self.weights_dir),
                local_files_only=True,
                trust_remote_code=False,
                device_map="auto",
            )
        except Exception as exc:
            self.cuda_ok = False
            self.cuda_reason = f"model_load_failed:{type(exc).__name__}"

    @property
    def ready(self) -> bool:
        if self.backend == "probe":
            return self.probe_echo
        return self.cuda_ok and self.weights_ok and self._model is not None

    def health(self) -> dict[str, Any]:
        return {
            "schema": "gpu-ocr-health/1",
            "engine_id": "deepseek_ocr_2",
            "model": self.model_id,
            "backend": self.backend,
            "status": "gpu_ready" if self.ready else "gpu_unavailable",
            "cuda_available": self.cuda_ok,
            "cuda_detail": self.cuda_reason,
            "weights_verified": self.weights_ok,
            "weights_detail": self.weights_reason,
            "vram_mib": self.vram_mib,
            "paid_fallback_allowed": False,
        }

    def infer(self, req: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic_ns()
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
            elapsed = (time.monotonic_ns() - started) // 1_000_000
            return {
                "status": "OK",
                "observations": [
                    {
                        "text": "probe_ok",
                        "source_sha": req.get("source_sha"),
                        "page": req.get("page"),
                        "dpi": req.get("dpi"),
                        "image_sha": hashlib.sha256(img_bytes).hexdigest() if img_bytes else None,
                        "latency_ms": elapsed,
                        "probe": True,
                    }
                ],
                "confidence": 1.0,
                "gaps": [],
            }

        if not self.ready:
            return {
                "status": "GPU_UNAVAILABLE",
                "observations": [],
                "confidence": 0.0,
                "gaps": ["gpu_unavailable", self.cuda_reason, self.weights_reason],
            }

        raw_b64 = req.get("image_b64")
        if not isinstance(raw_b64, str) or not raw_b64:
            return {
                "status": "ENGINE_UNAVAILABLE",
                "observations": [],
                "confidence": 0.0,
                "gaps": ["missing_image_b64"],
            }
        img_bytes = base64.b64decode(raw_b64)
        if len(img_bytes) > _MAX_IMAGE_BYTES:
            return {
                "status": "ENGINE_UNAVAILABLE",
                "observations": [],
                "confidence": 0.0,
                "gaps": ["image_too_large"],
            }

        try:
            import torch  # type: ignore[import-not-found]
            from PIL import Image

            torch.cuda.reset_peak_memory_stats()
            image = Image.open(io.BytesIO(img_bytes)).convert("RGB")
            if self._model is None or self._tokenizer is None:
                raise RuntimeError("offline model and tokenizer must be initialized")
            if hasattr(self._model, "infer"):
                text = str(
                    self._model.infer(
                        self._tokenizer,
                        prompt="Transcribe exact text from the image.",
                        image_file=image,
                    )
                )
            else:
                return {
                    "status": "ENGINE_UNAVAILABLE",
                    "observations": [],
                    "confidence": 0.0,
                    "gaps": ["model_infer_interface_missing"],
                }
            peak_mib = int(torch.cuda.max_memory_allocated() // (1024 * 1024))
            elapsed = (time.monotonic_ns() - started) // 1_000_000
            return {
                "status": "OK",
                "observations": [
                    {
                        "text": text,
                        "address": req.get("address"),
                        "latency_ms": elapsed,
                        "vram_peak_mib": peak_mib,
                    }
                ],
                "confidence": 0.0,
                "gaps": [],
            }
        except Exception as exc:
            elapsed = (time.monotonic_ns() - started) // 1_000_000
            return {
                "status": "ENGINE_UNAVAILABLE",
                "observations": [],
                "confidence": 0.0,
                "gaps": [f"infer_error:{type(exc).__name__}"],
                "latency_ms": elapsed,
            }


def make_server(
    host: str,
    port: int,
    *,
    backend: str = "auto",
    weights_dir: Path | None = None,
    probe_echo: bool = False,
    model_id: str = "deepseek-ocr-2",
) -> HTTPServer:
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(f"non_loopback_bind_forbidden:{host}")
    engine = _GpuBackend(
        backend=backend,
        weights_dir=weights_dir,
        probe_echo=probe_echo,
        model_id=model_id,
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
            if self.path != "/v1/ocr":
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
    parser = argparse.ArgumentParser(description="Loopback-only DeepSeek-OCR-2 GPU worker.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8091)
    parser.add_argument("--backend", choices=("auto", "probe"), default="auto")
    parser.add_argument("--probe-echo", action="store_true")
    parser.add_argument("--weights-dir", type=Path, default=None)
    parser.add_argument("--model-id", default="deepseek-ocr-2")
    args = parser.parse_args(argv)

    server = make_server(
        args.host,
        args.port,
        backend=args.backend,
        weights_dir=args.weights_dir,
        probe_echo=args.probe_echo,
        model_id=args.model_id,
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
