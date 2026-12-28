"""Offline PP-OCRv6 (OpenVINO FP32 / ORT) runner, CTC decoder, and conditional 2nd voice."""

from __future__ import annotations

import json
import math
import platform
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adapters.common.onnx_factory import verify_sha256sums_manifest
from adapters.common.text import detect_mixed_script
from adapters.ocr.engines.paddle_onnx import (
    PaddleOnnxSessions,
    build_live_paddle_runner,
    discover_paddle_weights,
    load_yml_character_dict,
)

ROOT = Path(__file__).resolve().parents[3]
PADDLE_ENGINES_DIR = ROOT / "engines/paddle-ocr"
LATIN_HOMOGLYPHS = frozenset("ABCEKMHOPTXabceopxy")
REQUIRED_DICT_SYMBOLS: tuple[str, ...] = ("−", "–", ",", ".", "×", "²", "³", "№", "∅", "%")
TESSERACT_555_ARGS: tuple[str, ...] = ("--oem", "1", "--psm", "7", "-c", "lstm_choice_mode=2")
DEFAULT_MARGIN_THRESHOLD = 0.25
FALLBACK_CER_DELTA_PP = 0.5


def verify_paddle_manifests(base_dir: Path = PADDLE_ENGINES_DIR) -> dict[str, str]:
    """Verify `engines/paddle-ocr/SHA256SUMS` against files on disk."""
    return verify_sha256sums_manifest(base_dir, require_non_empty=True)


def load_cyrillic_dictionary(base_dir: Path = PADDLE_ENGINES_DIR) -> tuple[str, ...]:
    """Load Cyrillic CTC dictionary and enforce zero Latin homoglyphs & required symbols."""
    dict_path = base_dir / "cyrillic_dict.txt"
    if not dict_path.is_file() or dict_path.is_symlink():
        raise FileNotFoundError(f"missing {dict_path}")
    tokens = [ln for ln in dict_path.read_text(encoding="utf-8").splitlines() if ln != ""]
    if not tokens:
        raise ValueError("empty_cyrillic_dictionary")
    bad_homoglyphs = sorted(set(tokens) & LATIN_HOMOGLYPHS)
    if bad_homoglyphs:
        raise ValueError(f"latin_homoglyphs_forbidden:{''.join(bad_homoglyphs)}")
    missing = [sym for sym in REQUIRED_DICT_SYMBOLS if sym not in tokens]
    if missing:
        raise ValueError(f"missing_required_symbols:{''.join(missing)}")
    return ("", *tokens)


def _module_available(name: str) -> bool:
    try:
        __import__(name)
        return True
    except Exception:
        return False


@dataclass(frozen=True)
class CpuBackendSelection:
    arch: str
    backend: str
    precision: str
    runtime_installed: bool
    fallback_used: bool = False


def select_cpu_backend(
    arch: str | None = None,
    *,
    has_openvino: bool | None = None,
    has_ort: bool | None = None,
    precision: str = "fp32",
) -> CpuBackendSelection:
    """Select FP32 CPU backend (`OpenVINO FP32` on x86_64, `ORT CPU` on ARM64)."""
    if precision.lower() != "fp32":
        raise ValueError("static_int8_forbidden_without_profile")
    norm_arch = (arch or platform.machine() or "x86_64").strip().lower()
    is_arm = norm_arch in ("aarch64", "arm64")
    ov_ok = _module_available("openvino") if has_openvino is None else bool(has_openvino)
    ort_ok = _module_available("onnxruntime") if has_ort is None else bool(has_ort)
    if is_arm:
        return CpuBackendSelection(norm_arch, "onnxruntime_cpu" if ort_ok else "unavailable", "fp32", ort_ok, False)
    if ov_ok:
        return CpuBackendSelection(norm_arch, "openvino_fp32", "fp32", True, False)
    if ort_ok:
        return CpuBackendSelection(norm_arch, "onnxruntime_cpu", "fp32", True, True)
    return CpuBackendSelection(norm_arch, "unavailable", "fp32", False, False)


def select_l1_recognizer(
    cer_v6_6pt: float, cer_v5_6pt: float, *, max_degradation_pp: float = FALLBACK_CER_DELTA_PP
) -> str:
    """Switch L1 to `eslav_pp_ocrv5_mobile_rec` if PP-OCRv6 degrades > 0.5 pp CER on 6 pt."""
    if not (math.isfinite(cer_v6_6pt) and math.isfinite(cer_v5_6pt)):
        raise ValueError("non_finite_cer")
    return (
        "eslav_pp_ocrv5_mobile_rec"
        if ((cer_v6_6pt - cer_v5_6pt) * 100.0) > max_degradation_pp
        else "pp_ocrv6_rec_cyrillic"
    )


def _softmax(row: Sequence[float]) -> list[float]:
    if not row:
        return []
    m = max(row)
    exps = [math.exp(v - m) for v in row]
    s = sum(exps) or 1.0
    return [e / s for e in exps]


@dataclass(frozen=True)
class CtcDecodedLine:
    text: str
    logits: tuple[tuple[float, ...], ...]
    top1_probs: tuple[float, ...]
    top2_probs: tuple[float, ...]
    step_margins: tuple[float, ...]
    min_margin: float
    mean_margin: float
    mean_confidence: float
    mean_entropy: float
    mixed_script: bool
    token_indices: tuple[int, ...] = ()

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "timesteps": len(self.logits),
            "vocab_size": len(self.logits[0]) if self.logits else 0,
            "min_margin": round(self.min_margin, 6),
            "mean_margin": round(self.mean_margin, 6),
            "mean_confidence": round(self.mean_confidence, 6),
            "mean_entropy": round(self.mean_entropy, 6),
            "mixed_script": self.mixed_script,
        }


def decode_ctc_logits(logits: Sequence[Sequence[float]], vocab: Sequence[str]) -> CtcDecodedLine:
    """Decode full `T x V` CTC logits while retaining raw logits and top-1/top-2 margins."""
    if not logits:
        raise ValueError("empty_ctc_logits")
    v_size = len(vocab)
    raw_rows: list[tuple[float, ...]] = []
    top1_list: list[float] = []
    top2_list: list[float] = []
    margins: list[float] = []
    entropies: list[float] = []
    chars: list[str] = []
    indices: list[int] = []
    prev_idx = -1
    for step in logits:
        if len(step) != v_size:
            raise ValueError(f"ctc_vocab_mismatch:{len(step)}!={v_size}")
        vals = tuple(float(v) for v in step)
        if not all(math.isfinite(v) for v in vals):
            raise ValueError("non_finite_ctc_logit")
        raw_rows.append(vals)
        probs = _softmax(vals)
        order = sorted(range(v_size), key=lambda i: probs[i], reverse=True)
        best_idx = order[0]
        p1, p2 = probs[best_idx], (probs[order[1]] if v_size > 1 else 0.0)
        top1_list.append(p1)
        top2_list.append(p2)
        margins.append(p1 - p2)
        entropies.append(-sum(p * math.log(p) for p in probs if p > 1e-12))
        if best_idx != 0 and best_idx != prev_idx:
            chars.append(vocab[best_idx])
            indices.append(best_idx)
        prev_idx = best_idx
    text = "".join(chars).strip()
    return CtcDecodedLine(
        text=text,
        logits=tuple(raw_rows),
        top1_probs=tuple(top1_list),
        top2_probs=tuple(top2_list),
        step_margins=tuple(margins),
        min_margin=min(margins),
        mean_margin=sum(margins) / len(margins),
        mean_confidence=sum(top1_list) / len(top1_list),
        mean_entropy=sum(entropies) / len(entropies),
        mixed_script=detect_mixed_script(text),
        token_indices=tuple(indices),
    )


def should_trigger_second_voice(
    decoded: CtcDecodedLine, *, margin_threshold: float = DEFAULT_MARGIN_THRESHOLD
) -> tuple[bool, str | None]:
    """Trigger conditional 2nd voice strictly on low top-1/top-2 CTC margin or mixed script."""
    if decoded.mixed_script:
        return True, "mixed_script"
    if decoded.min_margin < margin_threshold:
        return True, "low_ctc_margin"
    return False, None


def build_tesseract_second_voice_cmd(image_path: str | Path, lang: str = "rus") -> list[str]:
    """Build deterministic Tesseract 5.5.5 single-line choice-mode command."""
    return ["tesseract", str(image_path), "stdout", "-l", lang, *TESSERACT_555_ARGS]


@dataclass(frozen=True)
class SecondVoiceResult:
    triggered: bool
    reason: str | None
    engine_id: str | None
    text: str | None = None
    confidence: float = 0.0
    alternatives: tuple[str, ...] = ()
    command: tuple[str, ...] = ()


def run_conditional_second_voice(
    image: Any,
    decoded: CtcDecodedLine,
    *,
    preferred_engine: str = "parseq_ru",
    margin_threshold: float = DEFAULT_MARGIN_THRESHOLD,
    second_voice_fn: Callable[[Any, str], dict[str, Any]] | None = None,
) -> SecondVoiceResult:
    """Invoke conditional 2nd voice (`PARSeq-Russian ONNX` or `Tesseract 5.5.5`) when needed."""
    triggered, reason = should_trigger_second_voice(decoded, margin_threshold=margin_threshold)
    if not triggered:
        return SecondVoiceResult(triggered=False, reason=None, engine_id=None)
    if preferred_engine not in ("parseq_ru", "tesseract_555"):
        raise ValueError(f"unsupported_second_voice:{preferred_engine}")
    cmd = TESSERACT_555_ARGS if preferred_engine == "tesseract_555" else ()
    if second_voice_fn is None:
        return SecondVoiceResult(triggered=True, reason=reason, engine_id=preferred_engine, command=cmd)
    out = second_voice_fn(image, preferred_engine)
    text = str(out.get("text")) if out.get("text") is not None else None
    conf = float(out.get("confidence", 0.0))
    if not math.isfinite(conf):
        conf = 0.0
    alts = tuple(str(a) for a in (out.get("alternatives") or ()))
    return SecondVoiceResult(True, reason, preferred_engine, text, max(0.0, min(1.0, conf)), alts, cmd)


@dataclass(frozen=True)
class PaddleRunResult:
    status: str
    backend: str
    model_id: str
    words: tuple[dict[str, Any], ...] = ()
    gaps: tuple[str, ...] = ()
    second_voice_calls: int = 0
    diagnostics: dict[str, Any] = field(default_factory=dict)


class PaddleOcrV6Runner:
    """Fail-closed offline runner for PP-OCRv6 (`OpenVINO FP32`/`ORT`) + fallback + 2nd voice."""

    def __init__(
        self,
        *,
        base_dir: Path = PADDLE_ENGINES_DIR,
        weights_dir: Path | None = None,
        det_fn: Callable[[Any], Sequence[tuple[int, int, int, int]]] | None = None,
        rec_fn: Callable[[Any], Sequence[Sequence[float]]] | None = None,
        second_voice_fn: Callable[[Any, str], dict[str, Any]] | None = None,
        active_recognizer: str = "pp_ocrv6_rec_cyrillic",
        preferred_second_voice: str = "parseq_ru",
        margin_threshold: float = DEFAULT_MARGIN_THRESHOLD,
        arch: str | None = None,
        has_openvino: bool | None = None,
        has_ort: bool | None = None,
        precision: str = "fp32",
    ) -> None:
        if precision.lower() != "fp32":
            raise ValueError("static_int8_forbidden_without_profile")
        self.base_dir = base_dir
        self.weights_dir = weights_dir
        self.det_fn, self.rec_fn, self.second_voice_fn = det_fn, rec_fn, second_voice_fn
        self.active_recognizer = active_recognizer
        self.preferred_second_voice = preferred_second_voice
        self.margin_threshold = margin_threshold
        self.verified_manifests = verify_paddle_manifests(base_dir)
        self.manifest = json.loads((base_dir / "manifest.json").read_text(encoding="utf-8"))
        self.vocab = load_cyrillic_dictionary(base_dir)
        self.backend_info = select_cpu_backend(
            arch=arch, has_openvino=has_openvino, has_ort=has_ort, precision=precision
        )
        self._onnx_sessions: PaddleOnnxSessions | None = None

    def _try_bind_onnx(self) -> bool:
        if self.det_fn is not None and self.rec_fn is not None:
            return True
        if self.weights_dir is None or not self.backend_info.runtime_installed:
            return False
        layout = discover_paddle_weights(self.weights_dir)
        if layout is None or layout.det_path is None or self.active_recognizer not in layout.available_recognizers():
            return False
        if not (_module_available("onnxruntime") and _module_available("numpy") and _module_available("cv2")):
            return False
        sessions = self._onnx_sessions or PaddleOnnxSessions(layout)
        _sess, vocab = sessions._get_rec(self.active_recognizer)
        self._onnx_sessions = sessions
        self.vocab = vocab
        self.det_fn = sessions.detect_boxes
        self.rec_fn = lambda crop: sessions.recognize_crop_logits(crop, model_id=self.active_recognizer)
        return True

    def run(self, image: Any) -> PaddleRunResult:
        """Recognize an image line/page via PP-OCRv6 FP32 with conditional 2nd voice."""
        if not self._try_bind_onnx():
            diag = {"arch": self.backend_info.arch, "precision": "fp32"}
            if not self.backend_info.runtime_installed:
                return PaddleRunResult(
                    "RUNTIME_UNAVAILABLE",
                    self.backend_info.backend,
                    self.active_recognizer,
                    gaps=("paddle_runtime_unavailable",),
                    diagnostics=diag,
                )
            layout = discover_paddle_weights(self.weights_dir) if self.weights_dir is not None else None
            if (
                layout is None
                or layout.det_path is None
                or self.active_recognizer not in layout.available_recognizers()
            ):
                return PaddleRunResult(
                    "WEIGHTS_UNAVAILABLE",
                    self.backend_info.backend,
                    self.active_recognizer,
                    gaps=("paddle_weights_unavailable",),
                    diagnostics=diag,
                )
            return PaddleRunResult(
                "RUNTIME_UNAVAILABLE",
                self.backend_info.backend,
                self.active_recognizer,
                gaps=("paddle_session_loader_unconfigured",),
                diagnostics=diag,
            )

        if self.det_fn is None or self.rec_fn is None:
            raise RuntimeError("paddle_runner_uninitialized")
        boxes = list(self.det_fn(image))
        if not boxes:
            return PaddleRunResult("OCR_EMPTY", self.backend_info.backend, self.active_recognizer, gaps=("ocr_empty",))
        words: list[dict[str, Any]] = []
        sv_calls = 0
        for box in boxes:
            x0, y0, x1, y1 = (int(v) for v in box)
            crop = image.crop((x0, y0, x1, y1)) if hasattr(image, "crop") else image
            decoded = decode_ctc_logits(self.rec_fn(crop), self.vocab)
            sv = run_conditional_second_voice(
                crop,
                decoded,
                preferred_engine=self.preferred_second_voice,
                margin_threshold=self.margin_threshold,
                second_voice_fn=self.second_voice_fn,
            )
            sv_calls += int(sv.triggered)
            words.append(
                {
                    "text": decoded.text,
                    "confidence": round(decoded.mean_confidence, 4),
                    "mixed_script": decoded.mixed_script,
                    "ctc_min_margin": round(decoded.min_margin, 6),
                    "ctc_mean_margin": round(decoded.mean_margin, 6),
                    "ctc_entropy": round(decoded.mean_entropy, 6),
                    "ctc_logits": [list(row) for row in decoded.logits],
                    "model_id": self.active_recognizer,
                    "second_voice": {
                        "triggered": sv.triggered,
                        "reason": sv.reason,
                        "engine_id": sv.engine_id,
                        "text": sv.text,
                        "confidence": round(sv.confidence, 4),
                        "alternatives": list(sv.alternatives),
                    },
                    "quad": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]],
                }
            )
        status = "OK" if any(w["text"].strip() for w in words) else "OCR_EMPTY"
        return PaddleRunResult(
            status=status,
            backend=self.backend_info.backend,
            model_id=self.active_recognizer,
            words=tuple(words),
            gaps=() if status == "OK" else ("ocr_empty",),
            second_voice_calls=sv_calls,
            diagnostics={
                "arch": self.backend_info.arch,
                "precision": "fp32",
                "vocab_size": len(self.vocab),
                "box_count": len(boxes),
            },
        )


__all__ = [
    "DEFAULT_MARGIN_THRESHOLD",
    "FALLBACK_CER_DELTA_PP",
    "LATIN_HOMOGLYPHS",
    "PADDLE_ENGINES_DIR",
    "REQUIRED_DICT_SYMBOLS",
    "TESSERACT_555_ARGS",
    "CpuBackendSelection",
    "CtcDecodedLine",
    "PaddleOcrV6Runner",
    "PaddleRunResult",
    "SecondVoiceResult",
    "build_live_paddle_runner",
    "build_tesseract_second_voice_cmd",
    "decode_ctc_logits",
    "detect_mixed_script",
    "discover_paddle_weights",
    "load_cyrillic_dictionary",
    "load_yml_character_dict",
    "run_conditional_second_voice",
    "select_cpu_backend",
    "select_l1_recognizer",
    "should_trigger_second_voice",
    "verify_paddle_manifests",
]
