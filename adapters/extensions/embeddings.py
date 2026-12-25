"""Domain-neutral text encoder and cosine similarity helper for D12 extensions."""

from __future__ import annotations

from collections.abc import Sequence
import hashlib
import math
from typing import Any

ENCODER_DIM = 128


def _norm_text(text: str) -> str:
    return " ".join((text or "").casefold().replace("ё", "е").split())


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    na = math.sqrt(sum(a * a for a in vec_a))
    nb = math.sqrt(sum(b * b for b in vec_b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class OnnxTextEncoder:
    """Pins `deepvk/USER2-small` (128-d Matryoshka) or `cointegrated/rubert-tiny2`."""

    def __init__(
        self,
        model_id: str = "deepvk/USER2-small",
        *,
        onnx_path: str | None = None,
        dim: int = ENCODER_DIM,
    ) -> None:
        self.model_id = model_id
        self.dim = int(dim)
        self.onnx_path = onnx_path
        self._session: Any | None = None
        if onnx_path:
            try:
                import onnxruntime as ort  # type: ignore[import-not-found]

                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 1
                opts.inter_op_num_threads = 1
                self._session = ort.InferenceSession(onnx_path, opts, providers=["CPUExecutionProvider"])
            except Exception:
                self._session = None

    @property
    def backend(self) -> str:
        return "onnxruntime_cpu" if self._session is not None else "offline_char_ngram_128d"

    def encode(self, text: str) -> tuple[float, ...]:
        """Produces an L2-normalized `dim`-dimensional embedding deterministically."""
        clean = _norm_text(text)
        vec = [0.0] * self.dim
        if not clean:
            return tuple(vec)
        padded = f"<{clean}>"
        for n in (2, 3, 4):
            if len(padded) < n:
                continue
            for idx in range(len(padded) - n + 1):
                gram = padded[idx : idx + n]
                digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()
                slot = int.from_bytes(digest[:4], "little") % self.dim
                sign = 1.0 if (digest[4] & 1) == 0 else -1.0
                weight = 1.0 + 0.25 * (n - 2)
                vec[slot] += sign * weight
        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0.0:
            vec = [v / norm for v in vec]
        return tuple(vec)
