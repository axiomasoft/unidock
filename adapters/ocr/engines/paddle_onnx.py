"""Lazy FP32 ONNX Runtime loader for PP-OCRv6 / eslav_PP-OCRv5 with deterministic CPU defaults."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.common.numeric import parse_decimal_strict
from adapters.common.onnx_factory import create_deterministic_session
from adapters.common.text import detect_mixed_script as _detect_mixed_script
from adapters.ocr.engines.paddle_preprocess import (
    CropLocalizationPolicy,
    MultilineCropPolicy,
    _detect_line_bands,
    _to_bgr_array,
    _to_rgb_pil,
    _trim_outer_rules_and_pad,
    candidate_orientations,
    filter_and_order_det_boxes,
    prepare_rec_tensor,
    split_multiline_crop_strips,
)
from adapters.ocr.engines.paddle_vocab import (
    DEFAULT_WEIGHTS_ROOT,
    LOG_EPS,
    ROOT,
    CtcScriptPolicy,
    PaddleWeightsLayout,
    VocabScriptProfile,
    decode_probs_fast,
    discover_paddle_weights,
    inspect_vocab_scripts,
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


@dataclass(frozen=True)
class DualVoiceConsensusPolicy:
    """Typed policy certifying strict agreement between Tesseract and a Paddle ONNX voice."""

    min_paddle_confidence: float = 0.80
    min_paddle_margin: float = 0.05
    allow_decimal_equivalence: bool = True
    reject_mixed_script: bool = True


@dataclass(frozen=True)
class DualVoiceConsensusResult:
    """Result of comparing two independent local OCR readings."""

    agreed: bool
    match_kind: str  # "exact" | "decimal" | "disagree" | "rejected"
    reason: str
    value: str = ""


def _norm_ws(text: str) -> str:
    return " ".join((text or "").split())


def _compact_digit_spaces(text: str) -> str:
    """Remove whitespace strictly between adjacent digits for semantic Decimal comparison."""
    s = _norm_ws(text)
    out: list[str] = []
    n = len(s)
    for i, ch in enumerate(s):
        if (
            ch == " "
            and 0 < i < n - 1
            and s[i - 1].isascii()
            and s[i - 1].isdigit()
            and s[i + 1].isascii()
            and s[i + 1].isdigit()
        ):
            continue
        out.append(ch)
    return "".join(out)


_DEFAULT_DUAL_VOICE_POLICY = DualVoiceConsensusPolicy()


def evaluate_dual_voice_consensus(
    y_tess: str,
    paddle_res: Mapping[str, Any],
    policy: DualVoiceConsensusPolicy = _DEFAULT_DUAL_VOICE_POLICY,
) -> DualVoiceConsensusResult:
    """Accept dual-voice consensus only on exact match or exact Decimal equality with strong margin."""
    t_norm = _norm_ws(y_tess)
    p_norm = _norm_ws(str(paddle_res.get("text") or ""))
    if not t_norm or not p_norm:
        return DualVoiceConsensusResult(False, "rejected", "empty_candidate")
    if policy.reject_mixed_script and bool(paddle_res.get("mixed_script")):
        return DualVoiceConsensusResult(False, "rejected", "mixed_script")
    conf = float(paddle_res.get("confidence", 0.0))
    margin = float(paddle_res.get("min_margin", 0.0))
    if conf < policy.min_paddle_confidence or margin < policy.min_paddle_margin:
        if t_norm == p_norm:
            return DualVoiceConsensusResult(False, "rejected", "low_paddle_confidence", t_norm)
        return DualVoiceConsensusResult(False, "rejected", "low_paddle_confidence")
    if policy.allow_decimal_equivalence:
        d1 = parse_decimal_strict(_compact_digit_spaces(t_norm), reject_ambiguous_three_digit=False)
        d2 = parse_decimal_strict(_compact_digit_spaces(p_norm), reject_ambiguous_three_digit=False)
        if d1 is not None and d2 is not None and d1 == d2:
            kind = "exact" if t_norm == p_norm else "decimal"
            reason = "exact_text_match" if kind == "exact" else "exact_decimal_match"
            return DualVoiceConsensusResult(True, kind, reason, str(d1))
    if t_norm == p_norm:
        return DualVoiceConsensusResult(True, "exact", "exact_text_match", t_norm)
    return DualVoiceConsensusResult(False, "disagree", "text_mismatch")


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

    def vocab_profile(self, model_id: str) -> VocabScriptProfile:
        """Inspect Unicode script coverage for the selected recognizer vocabulary."""
        _sess, vocab = self._get_rec(model_id)
        return inspect_vocab_scripts(vocab)

    def supports_cyrillic(self, model_id: str) -> bool:
        """Return True when the recognizer vocabulary contains Cyrillic letters."""
        return self.vocab_profile(model_id).has_cyrillic

    def _run_rec_probs(self, image: Any, model_id: str) -> tuple[Any, tuple[str, ...]]:
        tensor = prepare_rec_tensor(image, rec_height=REC_HEIGHT, rec_max_width=REC_MAX_WIDTH)
        sess, vocab = self._get_rec(model_id)
        inp_name = sess.get_inputs()[0].name
        probs = sess.run(None, {inp_name: tensor})[0][0]
        return probs, vocab

    def recognize_crop_fast(
        self,
        image: Any,
        *,
        model_id: str = "eslav_pp_ocrv5_mobile_rec",
        script_policy: CtcScriptPolicy | None = None,
    ) -> dict[str, Any]:
        """Recognize one single-line crop returning decoded text and vectorized CTC stats."""
        probs, vocab = self._run_rec_probs(image, model_id)
        out = decode_probs_fast(probs, vocab, script_policy=script_policy)
        out["model_id"] = model_id
        return out

    def _aggregate_strip_results(
        self,
        results: list[dict[str, Any]],
        *,
        model_id: str,
        line_count: int,
        orientation_deg: int = 0,
        localized_boxes: int = 0,
    ) -> dict[str, Any]:
        kept = [r for r in results if str(r.get("text") or "").strip()] or results
        joined = " ".join(str(r.get("text") or "").strip() for r in kept if str(r.get("text") or "").strip())
        n = float(max(1, len(kept)))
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
            "line_count": line_count,
            "orientation_deg": orientation_deg,
            "localized_boxes": localized_boxes,
        }

    def _recognize_with_dbnet(
        self,
        cand_rgb: Any,
        *,
        model_id: str,
        loc_policy: CropLocalizationPolicy,
        script_policy: CtcScriptPolicy | None,
    ) -> tuple[dict[str, Any], int]:
        from PIL import Image, ImageOps

        padded = ImageOps.expand(cand_rgb, border=loc_policy.border_pad_px, fill=(255, 255, 255))
        pw, ph = padded.size
        if min(pw, ph) < loc_policy.upscale_min_side:
            sf = loc_policy.upscale_factor
            det_im = padded.resize((max(1, int(pw * sf)), max(1, int(ph * sf))), Image.Resampling.BICUBIC)
        else:
            det_im = padded
        raw_boxes = self.detect_boxes(det_im)
        boxes = filter_and_order_det_boxes(raw_boxes, det_im.width, det_im.height, loc_policy)
        if not boxes:
            return self.recognize_crop_fast(cand_rgb, model_id=model_id, script_policy=script_policy), 0
        results: list[dict[str, Any]] = []
        for bx in boxes:
            out = self.recognize_crop_fast(det_im.crop(bx), model_id=model_id, script_policy=script_policy)
            if str(out.get("text") or "").strip() and (
                float(out.get("confidence", 0.0)) >= loc_policy.min_box_conf or len(boxes) == 1
            ):
                results.append(out)
        if not results:
            return self.recognize_crop_fast(cand_rgb, model_id=model_id, script_policy=script_policy), 0
        agg = self._aggregate_strip_results(
            results, model_id=model_id, line_count=len(boxes), localized_boxes=len(boxes)
        )
        return agg, len(boxes)

    def recognize_crop_multiline(
        self,
        image: Any,
        *,
        model_id: str = "eslav_pp_ocrv5_mobile_rec",
        policy: MultilineCropPolicy | None = None,
        localization_policy: CropLocalizationPolicy | None = None,
        script_policy: CtcScriptPolicy | None = None,
    ) -> dict[str, Any]:
        """Localize text lines (DBNet + orientation probe + fallback strips) and decode via CTC."""
        loc_pol = localization_policy or CropLocalizationPolicy()
        eff_script = script_policy if script_policy is not None else CtcScriptPolicy()
        if loc_pol.use_dbnet and self.layout.det_path is not None:
            rgb = _to_rgb_pil(image)
            best_score = -1.0
            best_out: dict[str, Any] | None = None
            for deg, cand in candidate_orientations(rgb, loc_pol):
                out, n_boxes = self._recognize_with_dbnet(
                    cand, model_id=model_id, loc_policy=loc_pol, script_policy=eff_script
                )
                out["orientation_deg"] = deg
                out["localized_boxes"] = n_boxes
                text_ok = 1.0 if str(out.get("text") or "").strip() else 0.0
                score = float(out.get("confidence", 0.0)) * text_ok
                if best_out is None or score > best_score:
                    best_score = score
                    best_out = out
            if best_out is not None and str(best_out.get("text") or "").strip():
                return best_out
        strips = split_multiline_crop_strips(image, policy or MultilineCropPolicy())
        if len(strips) == 1:
            out = self.recognize_crop_fast(strips[0], model_id=model_id, script_policy=eff_script)
            out["line_count"] = 1
            out["orientation_deg"] = 0
            out["localized_boxes"] = 0
            return out
        results = [self.recognize_crop_fast(s, model_id=model_id, script_policy=eff_script) for s in strips]
        return self._aggregate_strip_results(results, model_id=model_id, line_count=len(strips))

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
    "CropLocalizationPolicy",
    "CtcScriptPolicy",
    "DualVoiceConsensusPolicy",
    "DualVoiceConsensusResult",
    "MultilineCropPolicy",
    "PaddleOnnxSessions",
    "PaddleWeightsLayout",
    "VocabScriptProfile",
    "_detect_line_bands",
    "_to_bgr_array",
    "_to_rgb_pil",
    "_trim_outer_rules_and_pad",
    "build_live_paddle_runner",
    "decode_probs_fast",
    "discover_paddle_weights",
    "evaluate_dual_voice_consensus",
    "inspect_vocab_scripts",
    "load_yml_character_dict",
    "probs_to_log_probs",
    "split_multiline_crop_strips",
]
