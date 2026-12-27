"""Lazy FP32 ONNX Runtime loader for PP-OCRv6 / eslav_PP-OCRv5 with deterministic CPU defaults."""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import threading
from typing import Any

from adapters.common.onnx_factory import create_deterministic_session
from adapters.common.text import detect_mixed_script as _detect_mixed_script

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_WEIGHTS_ROOT = Path(os.environ.get("UNIDOCK_MODELS_DIR", str(ROOT / "target/models"))) / "paddle"
DB_THRESH = 0.2
DB_BOX_THRESH = 0.45
DB_UNCLIP_RATIO = 1.4
DB_MAX_SIDE = 1280
REC_HEIGHT = 48
REC_MAX_WIDTH = 1600
IMAGENET_MEAN = (0.485, 0.456, 0.406)
IMAGENET_STD = (0.229, 0.224, 0.225)
LOG_EPS = 1e-9


@dataclass(frozen=True)
class MultilineCropPolicy:
    """Typed policy for splitting tall multi-line table cell crops into single-line strips."""

    min_height_for_split: int = 44
    ink_luma_threshold: int = 210
    row_ink_fraction: float = 0.012
    rule_ink_fraction: float = 0.85
    min_band_height: int = 8
    min_gap_height: int = 2
    pad_px: int = 4
    white_margin_px: int = 4
    max_lines: int = 12


@dataclass(frozen=True)
class PaddleWeightsLayout:
    root: Path
    det_path: Path | None
    det_yml: Path | None
    eslav_rec_path: Path | None
    eslav_rec_yml: Path | None
    v6_rec_path: Path | None
    v6_rec_yml: Path | None

    def rec_for_id(self, model_id: str) -> tuple[Path | None, Path | None]:
        if model_id == "eslav_pp_ocrv5_mobile_rec":
            return self.eslav_rec_path, self.eslav_rec_yml
        return self.v6_rec_path, self.v6_rec_yml

    def available_recognizers(self) -> tuple[str, ...]:
        out: list[str] = []
        if self.eslav_rec_path is not None and self.eslav_rec_yml is not None:
            out.append("eslav_pp_ocrv5_mobile_rec")
        if self.v6_rec_path is not None and self.v6_rec_yml is not None:
            out.append("pp_ocrv6_rec_cyrillic")
        return tuple(out)

    def to_probe_dict(self) -> dict[str, Any]:
        return {
            "weights_root": str(self.root),
            "det_available": self.det_path is not None,
            "det_path": str(self.det_path) if self.det_path else None,
            "eslav_rec_available": self.eslav_rec_path is not None,
            "v6_rec_available": self.v6_rec_path is not None,
            "available_recognizers": list(self.available_recognizers()),
        }


def _first_file(*candidates: Path) -> Path | None:
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def discover_paddle_weights(weights_dir: Path | str | None = None) -> PaddleWeightsLayout | None:
    """Discover local PP-OCRv6 / eslav_PP-OCRv5 ONNX weights without touching the network."""
    root = Path(weights_dir) if weights_dir is not None else DEFAULT_WEIGHTS_ROOT
    if not root.is_dir():
        return None
    det_path = _first_file(
        root / "PP-OCRv6_small_det/inference.onnx",
        root / "models/PP-OCRv6_small_det/inference.onnx",
        root / "extra/PP-OCRv6_small_det/inference.onnx",
        root / "pp_ocrv6_det.onnx",
    )
    det_yml = _first_file(
        root / "PP-OCRv6_small_det/inference.yml",
        root / "models/PP-OCRv6_small_det/inference.yml",
        root / "extra/PP-OCRv6_small_det/inference.yml",
    )
    eslav_path = _first_file(
        root / "eslav_PP-OCRv5_mobile_rec/inference.onnx",
        root / "extra/eslav_PP-OCRv5_mobile_rec/inference.onnx",
        root / "models/eslav_PP-OCRv5_mobile_rec/inference.onnx",
        root / "eslav_pp_ocrv5_mobile_rec.onnx",
    )
    eslav_yml = _first_file(
        root / "eslav_PP-OCRv5_mobile_rec/inference.yml",
        root / "extra/eslav_PP-OCRv5_mobile_rec/inference.yml",
        root / "models/eslav_PP-OCRv5_mobile_rec/inference.yml",
    )
    v6_path = _first_file(
        root / "PP-OCRv6_small_rec/inference.onnx",
        root / "models/PP-OCRv6_small_rec/inference.onnx",
        root / "extra/PP-OCRv6_small_rec/inference.onnx",
        root / "pp_ocrv6_rec_cyrillic.onnx",
    )
    v6_yml = _first_file(
        root / "PP-OCRv6_small_rec/inference.yml",
        root / "models/PP-OCRv6_small_rec/inference.yml",
        root / "extra/PP-OCRv6_small_rec/inference.yml",
    )
    if det_path is None and eslav_path is None and v6_path is None:
        return None
    return PaddleWeightsLayout(
        root=root,
        det_path=det_path,
        det_yml=det_yml,
        eslav_rec_path=eslav_path,
        eslav_rec_yml=eslav_yml,
        v6_rec_path=v6_path,
        v6_rec_yml=v6_yml,
    )


def _parse_yaml_character_dict_fallback(text: str) -> list[str]:
    lines = text.splitlines()
    in_dict = False
    chars: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if not in_dict:
            if stripped == "character_dict:":
                in_dict = True
            continue
        if stripped.startswith("- "):
            item = stripped[2:]
            if len(item) >= 2 and item[0] == "'" and item[-1] == "'":
                item = item[1:-1].replace("''", "'")
            elif len(item) >= 2 and item[0] == '"' and item[-1] == '"':
                item = item[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            chars.append(item)
        elif stripped and not raw.startswith((" ", "\t", "-")):
            break
    return chars


def load_yml_character_dict(yml_path: Path | str) -> tuple[str, ...]:
    """Load `PostProcess.character_dict` as CTC vocab `('', *chars, ' ')` matching ONNX `V`."""
    path = Path(yml_path)
    if not path.is_file():
        raise FileNotFoundError(f"missing_inference_yml:{path}")
    text = path.read_text(encoding="utf-8")
    chars: list[str] | None = None
    try:
        import yaml  # type: ignore[import-untyped]

        data = yaml.safe_load(text) or {}
        raw_dict = (data.get("PostProcess") or {}).get("character_dict")
        if isinstance(raw_dict, list):
            chars = [str(c) for c in raw_dict]
    except Exception:
        chars = None
    if chars is None:
        chars = _parse_yaml_character_dict_fallback(text)
    if not chars:
        raise ValueError(f"empty_character_dict:{path}")
    # Index 0 is CTC blank; final slot matches Paddle's trailing space token.
    return ("", *chars, " ")


def probs_to_log_probs(probs_2d: Any) -> list[list[float]]:
    """Convert post-softmax `(T, V)` probabilities to finite log-probabilities for CTC decoding."""
    out: list[list[float]] = []
    for row in probs_2d:
        out.append([math.log(max(float(p), LOG_EPS)) for p in row])
    return out


def decode_probs_fast(probs_2d: Any, vocab: tuple[str, ...]) -> dict[str, Any]:
    """Vectorized CTC greedy decoder over post-softmax `(T, V)` probabilities."""
    import numpy as np

    arr = np.asarray(probs_2d, dtype=np.float32)
    if arr.ndim == 3:
        arr = arr[0]
    t_steps, v_size = arr.shape
    if v_size != len(vocab):
        raise ValueError(f"ctc_vocab_mismatch:{v_size}!={len(vocab)}")
    if t_steps == 0:
        return {
            "text": "", "confidence": 0.0, "min_margin": 0.0, "mean_margin": 0.0,
            "mean_entropy": 0.0, "mixed_script": False, "timesteps": 0, "vocab_size": v_size,
        }
    best_idx = np.argmax(arr, axis=1)
    top2 = np.partition(arr, -2, axis=1)[:, -2:] if v_size >= 2 else np.pad(arr, ((0, 0), (1, 0)))
    p1 = top2[:, 1]
    p2 = top2[:, 0]
    margins = p1 - p2
    clipped = np.clip(arr, 1e-12, 1.0)
    entropies = -np.sum(clipped * np.log(clipped), axis=1)
    chars: list[str] = []
    char_confs: list[float] = []
    prev = -1
    for t in range(t_steps):
        idx = int(best_idx[t])
        if idx != 0 and idx != prev:
            chars.append(vocab[idx])
            char_confs.append(float(p1[t]))
        prev = idx
    text = "".join(chars).strip()
    return {
        "text": text,
        "confidence": float(np.mean(char_confs)) if char_confs else float(np.mean(p1)),
        "min_margin": float(np.min(margins)),
        "mean_margin": float(np.mean(margins)),
        "mean_entropy": float(np.mean(entropies)),
        "mixed_script": _detect_mixed_script(text),
        "timesteps": int(t_steps),
        "vocab_size": int(v_size),
    }


def _to_rgb_pil(image: Any) -> Any:
    from PIL import Image

    if hasattr(image, "convert"):
        return image.convert("RGB")
    import numpy as np

    arr = np.asarray(image, dtype=np.uint8)
    rgb = np.stack([arr, arr, arr], axis=-1) if arr.ndim == 2 else arr[:, :, ::-1]
    return Image.fromarray(rgb, mode="RGB")


def _trim_outer_rules_and_pad(rgb: Any, policy: MultilineCropPolicy) -> Any:
    from PIL import ImageOps

    w, h = rgb.size
    if w < 4 or h < 4:
        return ImageOps.expand(rgb, border=policy.white_margin_px, fill=(255, 255, 255))
    data = rgb.convert("L").tobytes()
    thr = policy.ink_luma_threshold
    max_col_ink = int(h * policy.rule_ink_fraction)
    max_row_ink = int(w * policy.rule_ink_fraction)
    col_counts = [sum(1 for y in range(h) if data[y * w + x] < thr) for x in range(w)]
    row_counts = [sum(1 for x in range(w) if data[y * w + x] < thr) for y in range(h)]
    x0 = next((x for x in range(w) if col_counts[x] <= max_col_ink), 0)
    x1 = next((x + 1 for x in range(w - 1, x0, -1) if col_counts[x] <= max_col_ink), w)
    y0 = next((y for y in range(h) if row_counts[y] <= max_row_ink), 0)
    y1 = next((y + 1 for y in range(h - 1, y0, -1) if row_counts[y] <= max_row_ink), h)
    cropped = rgb.crop((x0, y0, x1, y1)) if (x1 - x0 >= 4 and y1 - y0 >= 4) else rgb
    return ImageOps.expand(cropped, border=policy.white_margin_px, fill=(255, 255, 255))


def _detect_line_bands(gray_bytes: bytes, w: int, h: int, policy: MultilineCropPolicy) -> list[tuple[int, int]]:
    thr = policy.ink_luma_threshold
    max_col_ink = int(h * policy.rule_ink_fraction)
    content_cols = [x for x in range(w) if sum(1 for y in range(h) if gray_bytes[y * w + x] < thr) <= max_col_ink]
    if not content_cols:
        return []
    cw = float(len(content_cols))
    active: list[bool] = []
    for y in range(h):
        off = y * w
        ratio = sum(1 for x in content_cols if gray_bytes[off + x] < thr) / cw
        active.append(policy.row_ink_fraction <= ratio <= policy.rule_ink_fraction)
    raw: list[tuple[int, int]] = []
    start: int | None = None
    for y, flag in enumerate(active):
        if flag and start is None:
            start = y
        elif not flag and start is not None:
            raw.append((start, y))
            start = None
    if start is not None:
        raw.append((start, h))
    merged: list[tuple[int, int]] = []
    for y0, y1 in raw:
        if merged and (y0 - merged[-1][1]) < policy.min_gap_height:
            merged[-1] = (merged[-1][0], y1)
        else:
            merged.append((y0, y1))
    return [(y0, y1) for y0, y1 in merged if (y1 - y0) >= policy.min_band_height]


def split_multiline_crop_strips(image: Any, policy: MultilineCropPolicy | None = None) -> list[Any]:
    """Split a tall multi-line RGB crop into padded single-line RGB PIL strips top-to-bottom."""
    pol = policy or MultilineCropPolicy()
    rgb = _to_rgb_pil(image)
    w, h = rgb.size
    if h < pol.min_height_for_split or w < 4:
        return [_trim_outer_rules_and_pad(rgb, pol)]
    bands = _detect_line_bands(rgb.convert("L").tobytes(), w, h, pol)
    if len(bands) <= 1 or len(bands) > pol.max_lines:
        return [_trim_outer_rules_and_pad(rgb, pol)]
    strips: list[Any] = []
    for y0, y1 in bands:
        top = max(0, y0 - pol.pad_px)
        bot = min(h, y1 + pol.pad_px)
        strips.append(_trim_outer_rules_and_pad(rgb.crop((0, top, w, bot)), pol))
    return strips


def _to_bgr_array(image: Any) -> Any:
    import numpy as np

    if hasattr(image, "convert"):
        rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
        return rgb[:, :, ::-1].copy()
    arr = np.asarray(image, dtype=np.uint8)
    if arr.ndim == 2:
        return np.stack([arr, arr, arr], axis=-1)
    return arr[:, :, :3].copy()


def _ort_cpu_session(onnx_path: Path) -> Any:
    import onnxruntime as ort

    return create_deterministic_session(ort, onnx_path, use_gpu=False, log_severity_level=3)


class PaddleOnnxSessions:
    """Deterministic FP32 CPU ONNX Runtime sessions for PP-OCRv6 det/rec and eslav_PP-OCRv5 rec."""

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
            score = float(np.mean(prob[y : y + bh, x : x + bw]))
            if score < DB_BOX_THRESH:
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
    if layout is None or layout.det_path is None:
        return None
    if active_recognizer not in layout.available_recognizers():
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
