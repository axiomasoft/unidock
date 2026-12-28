"""Domain-neutral text encoder and cosine/dot similarity helpers for D12 extensions."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from adapters.extensions.lexers import norm_text

ENCODER_DIM = 128
TokenizeFn = Callable[[str], Mapping[str, Any]]


def dot_product(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Fast dot product for already L2-normalized unit vectors (avoids redundant sqrt)."""
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    return sum(a * b for a, b in zip(vec_a, vec_b, strict=False))


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b, strict=False))
    na = math.sqrt(sum(a * a for a in vec_a))
    nb = math.sqrt(sum(b * b for b in vec_b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _l2_normalize(values: Sequence[float], dim: int) -> tuple[float, ...]:
    vec = [float(values[idx]) if idx < len(values) else 0.0 for idx in range(dim)]
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0.0:
        vec = [v / norm for v in vec]
    return tuple(vec)


def _flatten_first_embedding(raw_out: Any) -> list[float]:
    cur = raw_out
    if hasattr(cur, "tolist"):
        cur = cur.tolist()
    while isinstance(cur, list) and cur and isinstance(cur[0], list):
        cur = cur[0]
    if not isinstance(cur, list):
        raise ValueError("onnx_output_not_vector")
    return [float(x) for x in cur]


class OnnxTextEncoder:
    """Deterministic text encoder supporting optional ONNX CPU runtime or honest char n-gram fallback."""

    def __init__(
        self,
        model_id: str = "deepvk/USER2-small",
        *,
        onnx_path: str | None = None,
        dim: int = ENCODER_DIM,
        tokenizer: TokenizeFn | None = None,
    ) -> None:
        self.model_id = model_id
        self.dim = int(dim)
        self.onnx_path = onnx_path
        self._tokenizer = tokenizer
        self._session: Any | None = None
        self._string_input_name: str | None = None
        self._onnx_ready = False
        self._fallback_reason: str | None = "no_onnx_model_configured"
        if onnx_path:
            self._init_onnx_session(onnx_path)

    def _init_onnx_session(self, onnx_path: str) -> None:
        try:
            import onnxruntime as ort

            from adapters.common.onnx_factory import create_deterministic_session

            session = create_deterministic_session(ort, onnx_path, use_gpu=False)
        except Exception as exc:
            self._session = None
            self._onnx_ready = False
            self._fallback_reason = f"onnx_session_unavailable:{type(exc).__name__}"
            return

        self._session = session
        if self._tokenizer is not None:
            self._onnx_ready = True
            self._fallback_reason = None
            return
        inputs = list(session.get_inputs()) if hasattr(session, "get_inputs") else []
        if len(inputs) == 1 and str(getattr(inputs[0], "type", "")) == "tensor(string)":
            self._string_input_name = str(inputs[0].name)
            self._onnx_ready = True
            self._fallback_reason = None
            return
        self._onnx_ready = False
        self._fallback_reason = "missing_tokenizer_for_onnx_session"

    @property
    def backend(self) -> str:
        return "onnxruntime_cpu" if self._onnx_ready and self._session is not None else "char_ngram_fallback"

    @property
    def fallback_reason(self) -> str | None:
        return None if self.backend == "onnxruntime_cpu" else self._fallback_reason

    def _encode_onnx(self, clean: str) -> tuple[float, ...]:
        if self._session is None:
            raise RuntimeError("onnx_session_unavailable")
        if self._tokenizer is not None:
            feeds = dict(self._tokenizer(clean))
        elif self._string_input_name is not None:
            feeds = {self._string_input_name: [clean]}
        else:
            raise RuntimeError("onnx_input_spec_unavailable")
        outputs = self._session.run(None, feeds)
        if not outputs:
            raise RuntimeError("onnx_empty_outputs")
        return _l2_normalize(_flatten_first_embedding(outputs[0]), self.dim)

    def _encode_char_ngram(self, clean: str) -> tuple[float, ...]:
        vec = [0.0] * self.dim
        padded = f"<{clean}>"
        for n in (2, 3, 4):
            if len(padded) < n:
                continue
            for idx in range(len(padded) - n + 1):
                gram = padded[idx : idx + n]
                digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()
                slot = int.from_bytes(digest[:4], "little") % self.dim
                sign = 1.0 if (digest[4] & 1) == 0 else -1.0
                vec[slot] += sign * (1.0 + 0.25 * (n - 2))
        return _l2_normalize(vec, self.dim)

    def encode(self, text: str) -> tuple[float, ...]:
        """Produces an L2-normalized `dim`-dimensional embedding honestly matching `self.backend`."""
        clean = norm_text(text)
        if not clean:
            return tuple(0.0 for _ in range(self.dim))
        if self._onnx_ready and self._session is not None:
            try:
                return self._encode_onnx(clean)
            except Exception as exc:
                self._onnx_ready = False
                self._fallback_reason = f"onnx_inference_failed:{type(exc).__name__}"
        return self._encode_char_ngram(clean)
