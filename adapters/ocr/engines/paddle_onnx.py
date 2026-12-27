"""Lazy FP32 ONNX Runtime loader for PP-OCRv6 / eslav_PP-OCRv5 with deterministic CPU defaults."""

from __future__ import annotations

from pathlib import Path
import threading
from typing import Any

from adapters.common.onnx_factory import create_deterministic_session
from adapters.common.text import detect_mixed_script as _detect_mixed_script
from adapters.ocr.engines.paddle_preprocess import (
    MultilineCropPolicy,
    _detect_line_bands,
    _to_bgr_array,
    _to_rgb_pil,
    _trim_outer_rules_and_pad,
    split_multiline_crop_strips,
)
from adapters.ocr.engines.paddle_vocab import (
    DEFAULT_WEIGHTS_ROOT,
    LOG_EPS,
    ROOT,
    PaddleWeightsLayout,
    decode_probs_fast,
    discover_paddle_weights,
    load_yml_character_dict,
    probs_to_log_probs,
)

DB_THRESH = 0.2
DB_BOX_THRESH = 0.45
DB_UNCLIP_RATIO = 1.4
DB_MAX_SIDE = 1280
REC_HEIGHT = 48
REC_MAX_WIDTH = 1600
IMAGENET_MEAN = (0.485, 0.456, 0.406)
IMAGENET_STD = (0.229, 0.224, 0.225)


def _ort_cpu_session(onnx_path: Path) -> Any:
    import onnxruntime as ort

    return create_deterministic_session(ort, onnx_path, use_gpu=False, log_severity_level=3)


class PaddleOnnxSessions:
    """Thread-safe deterministic FP32 CPU ONNX Runtime sessions for PP-OCRv6 and eslav_PP-OCRv5."""

    def __init__(self, layout: PaddleWeightsLayout) -> None:
        self.layout = layout
        self._lock = threading.Lock()
        self._det_sess: Any = None
        self._rec_sessions: dict[str, tuple[Any, tuple[str, ...]]] = {}

    def _get_det(self) -> Any:
        if self.layout.det_path is None:
            raise FileNotFoundError("paddle_det_weights_missing")
        if self._det_sess is not None:
            return self._det_sess
        with self._lock:
            if self._det_sess is None:
                self._det_sess = _ort_cpu_session(self.layout.det_path)
            return self._det_sess

    def _get_rec(self, model_id: str) -> tuple[Any, tuple[str, ...]]:
        cached = self._rec_sessions.get(model_id)
        if cached is not None:
            return cached
        with self._lock:
            cached = self._rec_sessions.get(model_id)
            if cached is not None:
                return cached
            onnx_p, yml_p = self.layout.rec_for_id(model_id)
            if onnx_p is None or yml_p is None:
                raise FileNotFoundError(f"paddle_rec_weights_missing:{model_id}")
            vocab = load_yml_character_dict(yml_p)
            sess = _ort_cpu_session(onnx_p)
            self._rec_sessions[model_id] = (sess, vocab)
            return sess, vocab

    def detect_boxes(self, image: Any, *, max_side: int = DB_MAX_SIDE) -> list[tuple[int, int, int, int]]:
        """Run DBNet text detection and return reading-order `(x0, y0, x1, y1)` pixel boxes."""
        import cv2
        import numpy as np

        bgr = _to_bgr_array(image)
        orig_h, orig_w = bgr.shape[:2]
        if orig_h < 4 or orig_w < 4:
            return []
        scale = min(1.0, float(max_side) / float(max(orig_h, orig_w)))
        rw = max(32, int(round(orig_w * scale / 32.0)) * 32)
        rh = max(32, int(round(orig_h * scale / 32.0)) * 32)
        resized = cv2.resize(bgr, (rw, rh), interpolation=cv2.INTER_LINEAR).astype(np.float32) / 255.0
        mean = np.asarray(IMAGENET_MEAN, dtype=np.float32).reshape(1, 1, 3)
        std = np.asarray(IMAGENET_STD, dtype=np.float32).reshape(1, 1, 3)
        norm = ((resized - mean) / std).transpose(2, 0, 1)[None, ...]
        sess = self._get_det()
        inp_name = sess.get_inputs()[0].name
        prob = sess.run(None, {inp_name: norm})[0][0, 0]
        bitmap = (prob > DB_THRESH).astype(np.uint8)
        contours, _ = cv2.findContours(bitmap, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        sx = orig_w / float(rw)
        sy = orig_h / float(rh)
        boxes: list[tuple[int, int, int, int]] = []
        for cnt in contours:
            x, y, bw, bh = cv2.boundingRect(cnt)
            if bw < 3 or bh < 3:
                continue
            if float(np.mean(prob[y : y + bh, x : x + bw])) < DB_BOX_THRESH:
                continue
            pad = (bw * bh * DB_UNCLIP_RATIO) / max(1.0, 2.0 * (bw + bh))
            x0 = max(0, int(round((x - pad) * sx)))
            y0 = max(0, int(round((y - pad) * sy)))
            x1 = min(orig_w, int(round((x + bw + pad) * sx)))
            y1 = min(orig_h, int(round((y + bh + pad) * sy)))
            if x1 > x0 + 2 and y1 > y0 + 2:
                boxes.append((x0, y0, x1, y1))
        boxes.sort(key=lambda b: (b[1] // 16, b[0]))
        return boxes

    def _run_rec_probs(self, image: Any, model_id: str) -> tuple[Any, tuple[str, ...]]:
        import cv2
        import numpy as np

        bgr = _to_bgr_array(image)
        h, w = bgr.shape[:2]
        if h < 1 or w < 1:
            raise ValueError("empty_crop")
        target_w = max(REC_HEIGHT, min(REC_MAX_WIDTH, int(round(w * (REC_HEIGHT / float(h))))))
        resized = cv2.resize(bgr, (target_w, REC_HEIGHT), interpolation=cv2.INTER_LINEAR).astype(np.float32)
        norm = ((resized / 255.0) - 0.5) / 0.5
        tensor = norm.transpose(2, 0, 1)[None, ...]
        sess, vocab = self._get_rec(model_id)
        inp_name = sess.get_inputs()[0].name
        probs = sess.run(None, {inp_name: tensor})[0][0]
        return probs, vocab

    def recognize_crop_fast(self, image: Any, *, model_id: str = "eslav_pp_ocrv5_mobile_rec") -> dict[str, Any]:
        """Recognize one single-line crop returning decoded text and vectorized CTC stats."""
        probs, vocab = self._run_rec_probs(image, model_id)
        out = decode_probs_fast(probs, vocab)
        out["model_id"] = model_id
        return out

    def recognize_crop_multiline(
        self,
        image: Any,
        *,
        model_id: str = "eslav_pp_ocrv5_mobile_rec",
        policy: MultilineCropPolicy | None = None,
    ) -> dict[str, Any]:
        """Preserve native aspect ratio and split multi-line cell crops before CTC recognition."""
        strips = split_multiline_crop_strips(image, policy or MultilineCropPolicy())
        if len(strips) == 1:
            out = self.recognize_crop_fast(strips[0], model_id=model_id)
            out["line_count"] = 1
            return out
        results = [self.recognize_crop_fast(s, model_id=model_id) for s in strips]
        kept = [r for r in results if str(r.get("text") or "").strip()] or results
        joined = " ".join(str(r.get("text") or "").strip() for r in kept if str(r.get("text") or "").strip())
        n = float(len(kept))
        return {
            "text": joined,
            "confidence": sum(float(r.get("confidence", 0.0)) for r in kept) / n,
            "min_margin": min(float(r.get("min_margin", 0.0)) for r in kept),
            "mean_margin": sum(float(r.get("mean_margin", 0.0)) for r in kept) / n,
            "mean_entropy": sum(float(r.get("mean_entropy", 0.0)) for r in kept) / n,
            "mixed_script": _detect_mixed_script(joined),
            "timesteps": sum(int(r.get("timesteps", 0)) for r in results),
            "vocab_size": int(kept[0].get("vocab_size", 0)),
            "model_id": model_id,
            "line_count": len(strips),
        }

    def recognize_crop_logits(self, image: Any, *, model_id: str = "eslav_pp_ocrv5_mobile_rec") -> list[list[float]]:
        """Recognize one crop returning finite log-probs `(T, V)` compatible with `decode_ctc_logits`."""
        probs, _vocab = self._run_rec_probs(image, model_id)
        return probs_to_log_probs(probs)


def build_live_paddle_runner(
    weights_dir: Path | str | None = None,
    *,
    active_recognizer: str = "eslav_pp_ocrv5_mobile_rec",
    **kwargs: Any,
) -> Any | None:
    """Build a live `PaddleOcrV6Runner` when local ONNX weights and ORT are installed."""
    from adapters.ocr.engines.paddle_runner import PaddleOcrV6Runner

    layout = discover_paddle_weights(weights_dir)
    if layout is None or layout.det_path is None or active_recognizer not in layout.available_recognizers():
        return None
    try:
        import cv2  # noqa: F401
        import numpy  # noqa: F401
        import onnxruntime  # noqa: F401
    except Exception:
        return None
    sessions = PaddleOnnxSessions(layout)
    _sess, vocab = sessions._get_rec(active_recognizer)
    runner = PaddleOcrV6Runner(
        weights_dir=layout.root,
        det_fn=sessions.detect_boxes,
        rec_fn=lambda crop: sessions.recognize_crop_logits(crop, model_id=active_recognizer),
        active_recognizer=active_recognizer,
        **kwargs,
    )
    runner.vocab = vocab
    return runner


__all__ = [
    "DB_BOX_THRESH",
    "DB_MAX_SIDE",
    "DB_THRESH",
    "DB_UNCLIP_RATIO",
    "DEFAULT_WEIGHTS_ROOT",
    "IMAGENET_MEAN",
    "IMAGENET_STD",
    "LOG_EPS",
    "REC_HEIGHT",
    "REC_MAX_WIDTH",
    "ROOT",
    "MultilineCropPolicy",
    "PaddleOnnxSessions",
    "PaddleWeightsLayout",
    "_detect_line_bands",
    "_to_bgr_array",
    "_to_rgb_pil",
    "_trim_outer_rules_and_pad",
    "build_live_paddle_runner",
    "decode_probs_fast",
    "discover_paddle_weights",
    "load_yml_character_dict",
    "probs_to_log_probs",
    "split_multiline_crop_strips",
]
