"""Paddle ONNX weights discovery, YAML character dictionary loader, and vectorized CTC decoding."""

from __future__ import annotations

import math
import os
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.common.text import detect_mixed_script as _detect_mixed_script

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_WEIGHTS_ROOT = Path(os.environ.get("UNIDOCK_MODELS_DIR", str(ROOT / "target/models"))) / "paddle"
LOG_EPS = 1e-9
DEFAULT_EXCLUDED_NAME_PREFIXES: tuple[str, ...] = (
    "GREEK",
    "DINGBAT",
    "CIRCLED",
    "ROMAN",
    "SMALL",
    "MODIFIER",
)


@dataclass(frozen=True)
class VocabScriptProfile:
    """Summary of Unicode script coverage in a CTC recognizer vocabulary."""

    vocab_size: int
    has_cyrillic: bool
    has_latin: bool
    has_cjk: bool
    has_digits: bool
    script_counts: dict[str, int]


@dataclass(frozen=True)
class CtcScriptPolicy:
    """Typed policy controlling Unicode-category CTC vocabulary masking and token coherence."""

    exclude_name_prefixes: tuple[str, ...] = DEFAULT_EXCLUDED_NAME_PREFIXES
    allow_latin: bool = True
    token_script_coherence: bool = True
    latin_margin_advantage: float = 0.08


def _char_script(ch: str) -> str:
    if not ch:
        return "BLANK"
    if ch.isspace():
        return "SPACE"
    if ch.isascii() and ch.isdigit():
        return "DIGIT"
    nm = unicodedata.name(ch, "")
    if not nm:
        return "UNKNOWN"
    return nm.split()[0]


def inspect_vocab_scripts(vocab: Sequence[str]) -> VocabScriptProfile:
    """Inspect Unicode script counts inside a recognizer vocabulary via `unicodedata.name`."""
    counts: Counter[str] = Counter()
    for ch in vocab:
        counts[_char_script(ch)] += 1
    return VocabScriptProfile(
        vocab_size=len(vocab),
        has_cyrillic=counts.get("CYRILLIC", 0) > 0,
        has_latin=counts.get("LATIN", 0) > 0,
        has_cjk=counts.get("CJK", 0) > 0,
        has_digits=counts.get("DIGIT", 0) > 0,
        script_counts=dict(counts.most_common(12)),
    )


def build_vocab_mask(vocab: Sequence[str], policy: CtcScriptPolicy) -> Any:
    """Build a boolean numpy mask over `vocab` using Unicode names (no hardcoded glyph tables)."""
    import numpy as np

    mask = np.ones(len(vocab), dtype=bool)
    excluded = tuple(p.upper() for p in policy.exclude_name_prefixes)
    for idx, ch in enumerate(vocab):
        if not ch or ch.isspace():
            continue
        nm = unicodedata.name(ch, "")
        if excluded and nm.startswith(excluded) or not policy.allow_latin and nm.startswith("LATIN"):
            mask[idx] = False
    return mask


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
    in_dict = False
    chars: list[str] = []
    for raw in text.splitlines():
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
        import yaml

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
    return ("", *chars, " ")


def probs_to_log_probs(probs_2d: Any) -> list[list[float]]:
    """Convert post-softmax `(T, V)` probabilities to finite log-probabilities for CTC decoding."""
    try:
        import numpy as np

        arr = np.asarray(probs_2d, dtype=np.float64)
        return np.log(np.maximum(arr, LOG_EPS)).tolist()
    except Exception:
        return [[math.log(max(float(p), LOG_EPS)) for p in row] for row in probs_2d]


def _greedy_collapse_steps(
    best_idx: Any, p1: Any, vocab: Sequence[str]
) -> tuple[list[tuple[int, int, str, float]], str]:
    chars: list[tuple[int, int, str, float]] = []
    prev = -1
    for t in range(len(best_idx)):
        idx = int(best_idx[t])
        if idx != 0 and idx != prev:
            chars.append((t, idx, vocab[idx], float(p1[t])))
        prev = idx
    return chars, "".join(c[2] for c in chars)


def _apply_token_script_coherence(
    arr: Any,
    chars: list[tuple[int, int, str, float]],
    vocab: Sequence[str],
    policy: CtcScriptPolicy,
) -> list[tuple[int, int, str, float]]:
    """Re-decode mixed Cyrillic/Latin whitespace-delimited tokens under their dominant script mask."""
    import numpy as np

    if not chars or not policy.token_script_coherence or not policy.allow_latin:
        return chars
    spans: list[list[tuple[int, int, str, float]]] = []
    cur: list[tuple[int, int, str, float]] = []
    for item in chars:
        if item[2].isspace():
            if cur:
                spans.append(cur)
                cur = []
            spans.append([item])
        else:
            cur.append(item)
    if cur:
        spans.append(cur)

    cyr_mask = build_vocab_mask(
        vocab,
        CtcScriptPolicy(
            exclude_name_prefixes=policy.exclude_name_prefixes, allow_latin=False, token_script_coherence=False
        ),
    )
    lat_mask = np.ones(len(vocab), dtype=bool)
    for i, ch in enumerate(vocab):
        if ch and not ch.isspace() and unicodedata.name(ch, "").startswith(("CYRILLIC", *policy.exclude_name_prefixes)):
            lat_mask[i] = False

    out: list[tuple[int, int, str, float]] = []
    for sp in spans:
        if len(sp) == 1 and sp[0][2].isspace():
            out.extend(sp)
            continue
        cyr_scores = [c[3] for c in sp if _char_script(c[2]) == "CYRILLIC"]
        lat_scores = [c[3] for c in sp if _char_script(c[2]) == "LATIN"]
        if not (cyr_scores and lat_scores):
            out.extend(sp)
            continue
        dominant_is_lat = (sum(lat_scores) / len(lat_scores)) > (
            sum(cyr_scores) / len(cyr_scores)
        ) + policy.latin_margin_advantage
        dom_mask = lat_mask if dominant_is_lat else cyr_mask
        target_script = "CYRILLIC" if dominant_is_lat else "LATIN"
        for t, idx, ch, conf in sp:
            if _char_script(ch) != target_script:
                out.append((t, idx, ch, conf))
                continue
            row = arr[t] * dom_mask
            alt_idx = int(np.argmax(row))
            if alt_idx != 0 and float(row[alt_idx]) > 0.0:
                out.append((t, alt_idx, vocab[alt_idx], float(row[alt_idx])))
            else:
                out.append((t, idx, ch, conf))
    return out


def decode_probs_fast(
    probs_2d: Any,
    vocab: tuple[str, ...],
    *,
    script_policy: CtcScriptPolicy | None = None,
) -> dict[str, Any]:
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
            "text": "",
            "confidence": 0.0,
            "min_margin": 0.0,
            "mean_margin": 0.0,
            "mean_entropy": 0.0,
            "mixed_script": False,
            "timesteps": 0,
            "vocab_size": v_size,
        }
    masked = arr
    if script_policy is not None:
        mask = build_vocab_mask(vocab, script_policy)
        masked = arr.copy()
        masked[:, ~mask] = 0.0
    best_idx = np.argmax(masked, axis=1)
    top2 = np.partition(masked, -2, axis=1)[:, -2:] if v_size >= 2 else np.pad(masked, ((0, 0), (1, 0)))
    p1 = top2[:, 1]
    p2 = top2[:, 0]
    margins = p1 - p2
    clipped = np.clip(arr, 1e-12, 1.0)
    entropies = -np.sum(clipped * np.log(clipped), axis=1)
    chars, _ = _greedy_collapse_steps(best_idx, p1, vocab)
    if script_policy is not None and script_policy.token_script_coherence:
        chars = _apply_token_script_coherence(masked, chars, vocab, script_policy)
    char_confs = [c[3] for c in chars]
    text = "".join(c[2] for c in chars).strip()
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


__all__ = [
    "DEFAULT_EXCLUDED_NAME_PREFIXES",
    "DEFAULT_WEIGHTS_ROOT",
    "LOG_EPS",
    "ROOT",
    "CtcScriptPolicy",
    "PaddleWeightsLayout",
    "VocabScriptProfile",
    "build_vocab_mask",
    "decode_probs_fast",
    "discover_paddle_weights",
    "inspect_vocab_scripts",
    "load_yml_character_dict",
    "probs_to_log_probs",
]
