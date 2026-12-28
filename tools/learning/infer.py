"""Isolated single-operation CPU inference runner (`critic_v2`, `tsr_edges`, `calibration`, `pp_ocrv6_rec`, `tesseract_v2`)."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from PIL import Image

from .io_utils import sigmoid

MODEL = Path("/model")


def verify_and_load_critic_v2(model_dir: Path = MODEL):
    """Fail-closed loader verifying critic_v2.manifest.json (`weights_sha256`, `param_count`) before loading."""
    from adapters.ocr.engines.critic_v2 import MultiTaskCellCriticV2Model

    weights_path = model_dir / "critic_v2.weights.bin"
    manifest_path = model_dir / "critic_v2.manifest.json"
    if weights_path.is_symlink() or not weights_path.is_file():
        raise FileNotFoundError("missing critic_v2.weights.bin")
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise FileNotFoundError("missing critic_v2.manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("invalid_critic_v2_manifest")
    raw_weights = weights_path.read_bytes()
    actual_sha = hashlib.sha256(raw_weights).hexdigest()
    expected_sha = str(manifest.get("weights_sha256") or "").strip().lower()
    if not expected_sha or actual_sha != expected_sha:
        raise ValueError(f"critic_v2_weights_sha_mismatch:{actual_sha}!={expected_sha}")
    model = MultiTaskCellCriticV2Model.from_canonical_bytes(
        raw_weights,
        precision=str(manifest.get("precision", "fp32")),
    )
    expected_params = manifest.get("param_count")
    actual_params = len(model.flat_weights())
    if type(expected_params) is not int or expected_params != actual_params:
        raise ValueError(f"critic_v2_param_count_mismatch:{actual_params}!={expected_params}")
    return model, manifest


def _load_critic_v2(model_dir: Path = MODEL):
    model, _manifest = verify_and_load_critic_v2(model_dir)

    def predict(im: Image.Image, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        m = meta or {}
        return model.predict(
            im,
            y1=str(m.get("y1") or ""),
            y2=str(m.get("y2") or ""),
            ctc_stats=m.get("ctc_stats") if isinstance(m.get("ctc_stats"), dict) else None,
            mixed_script=bool(m.get("mixed_script", False)),
        ).to_observation_dict()

    return predict


def _load_tsr_edges(model_dir: Path = MODEL):
    model_path = model_dir / "tsr_edge_model.json"
    if model_path.is_symlink() or not model_path.is_file():
        raise FileNotFoundError("missing tsr_edge_model.json")
    doc = json.loads(model_path.read_text(encoding="utf-8"))
    clf = doc.get("classifier") or {}
    weights = [float(w) for w in clf["weights"]]
    bias = float(clf["bias"])

    def predict(_im: Image.Image | None, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        feats = [float(v) for v in (meta or {}).get("features", ())]
        if len(feats) != len(weights):
            raise ValueError(f"tsr_feature_len_mismatch:{len(feats)}!={len(weights)}")
        z = bias + sum(w * x for w, x in zip(weights, feats, strict=False))
        prob = sigmoid(z)
        return {"p_edge": round(prob, 6), "label": int(prob >= 0.5)}

    return predict


def _load_calibration(model_dir: Path = MODEL):
    from adapters.ocr.cascade.post_calibration import (
        BetaCalibrator,
        InductiveVennAbers,
        TreeEnsembleMetaScorer,
    )

    scorer_path = model_dir / "meta_scorer.json"
    cal_path = model_dir / "post_calibrator.json"
    if scorer_path.is_symlink() or not scorer_path.is_file():
        raise FileNotFoundError("missing meta_scorer.json")
    if cal_path.is_symlink() or not cal_path.is_file():
        raise FileNotFoundError("missing post_calibrator.json")
    scorer = TreeEnsembleMetaScorer.from_dict(json.loads(scorer_path.read_text(encoding="utf-8")))
    cal_doc = json.loads(cal_path.read_text(encoding="utf-8"))
    cal = (
        InductiveVennAbers.from_dict(cal_doc)
        if cal_doc.get("kind") == "ivap" or "isotonic_p0" in cal_doc
        else BetaCalibrator.from_dict(cal_doc)
    )

    def predict(_im: Image.Image | None, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        feats = (meta or {}).get("features") or {}
        raw = scorer.predict_proba(feats)
        calibrated = cal.predict(raw)
        return {"raw_score": round(raw, 6), "score": round(calibrated, 6)}

    return predict


def _load_pp_ocrv6_rec(model_dir: Path = MODEL):
    from adapters.ocr.engines.paddle_runner import PaddleOcrV6Runner

    runner = PaddleOcrV6Runner(weights_dir=model_dir)

    def recognize(im: Image.Image) -> dict[str, Any]:
        res = runner.run(im)
        return {
            "status": res.status,
            "backend": res.backend,
            "model_id": res.model_id,
            "words": list(res.words),
            "gaps": list(res.gaps),
        }

    return recognize


def _load_tesseract_v2(model_dir: Path = MODEL):
    def ocr(im: Image.Image) -> str | None:
        buf = io.BytesIO()
        im.convert("RGB").save(buf, format="PPM")
        tess_bin = shutil.which("tesseract")
        if tess_bin is None:
            raise FileNotFoundError("tesseract executable not found on PATH")
        proc = subprocess.run(  # noqa: S603
            [
                tess_bin,
                "stdin",
                "stdout",
                "--tessdata-dir",
                str(model_dir),
                "-l",
                "rus",
                "--oem",
                "1",
                "--psm",
                "7",
                "-c",
                "lstm_choice_mode=2",
            ],
            check=True,
            input=buf.getvalue(),
            stdout=subprocess.PIPE,
            timeout=10,
        )
        return proc.stdout.decode("utf-8", errors="replace").strip() or None

    return ocr


def handler(op: str, *, model_dir: Path = MODEL):
    if op == "critic_v2":
        return _load_critic_v2(model_dir)
    if op == "tsr_edges":
        return _load_tsr_edges(model_dir)
    if op == "calibration":
        return _load_calibration(model_dir)
    if op == "pp_ocrv6_rec":
        return _load_pp_ocrv6_rec(model_dir)
    if op == "parseq_ru":
        raise RuntimeError("parseq_ru_weights_unavailable")
    if op == "tesseract_v2":
        return _load_tesseract_v2(model_dir)
    if op == "ink":
        return lambda im: im.convert("L").point(lambda x: 255 if x < 125 else 0).getbbox()
    raise ValueError(f"unsupported_infer_op:{op}")


def run_infer_dir(
    op: str, *, model_dir: Path = MODEL, inputs_dir: Path = Path("/inputs"), out_dir: Path = Path("/out")
) -> dict[str, list[Any]]:
    predict = handler(op, model_dir=model_dir)
    meta_path = inputs_dir / "metadata.json"
    crop_meta: dict[str, dict[str, Any]] = (
        json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    )
    answers: dict[str, list[Any]] = {}
    if op in ("tsr_edges", "calibration"):
        for stem, meta in sorted(crop_meta.items()):
            start = time.perf_counter()
            error = None
            try:
                answer = predict(None, meta)
            except Exception as exc:
                answer, error = None, type(exc).__name__
            answers[stem] = [answer, round((time.perf_counter() - start) * 1000, 4), error]
    else:
        for path in sorted(inputs_dir.glob("*.png")):
            start = time.perf_counter()
            with Image.open(path) as im:
                error = None
                try:
                    rgb = im.convert("RGB")
                    answer = predict(rgb, crop_meta.get(path.stem)) if op == "critic_v2" else predict(rgb)
                except subprocess.CalledProcessError as exc:
                    answer, error = None, f"reader_exit_{exc.returncode}"
                except subprocess.TimeoutExpired:
                    answer, error = None, "timeout"
                except Exception as exc:
                    answer, error = None, type(exc).__name__
            answers[path.stem] = [answer, round((time.perf_counter() - start) * 1000, 4), error]
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.json").write_text(json.dumps(answers, allow_nan=False), encoding="utf-8")
    return answers


if __name__ == "__main__":
    run_infer_dir(sys.argv[1])
