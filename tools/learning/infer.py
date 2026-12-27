"""Isolated single-operation CPU inference runner (`critic_v2`, `pp_ocrv6_rec`, `parseq_ru`, `tesseract_v2`)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

from PIL import Image

MODEL = Path("/model")


def _load_critic_v2():
    from adapters.ocr.engines.critic_v2 import MultiTaskCellCriticV2Model

    weights_path = MODEL / "critic_v2.weights.bin"
    if not weights_path.is_file():
        raise FileNotFoundError("missing critic_v2.weights.bin")
    model = MultiTaskCellCriticV2Model.from_canonical_bytes(weights_path.read_bytes())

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


def _load_pp_ocrv6_rec():
    from adapters.ocr.engines.paddle_runner import PaddleOcrV6Runner

    runner = PaddleOcrV6Runner(weights_dir=MODEL)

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


def _load_tesseract_v2():
    import io

    def ocr(im: Image.Image) -> str | None:
        buf = io.BytesIO()
        im.convert("RGB").save(buf, format="PPM")
        proc = subprocess.run(
            [
                "tesseract",
                "stdin",
                "stdout",
                "--tessdata-dir",
                str(MODEL),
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


def handler(op: str):
    if op == "critic_v2":
        return _load_critic_v2()
    if op == "pp_ocrv6_rec":
        return _load_pp_ocrv6_rec()
    if op == "parseq_ru":
        raise RuntimeError("parseq_ru_weights_unavailable")
    if op == "tesseract_v2":
        return _load_tesseract_v2()
    if op == "ink":
        return lambda im: im.convert("L").point(lambda x: 255 if x < 125 else 0).getbbox()
    raise ValueError(f"unsupported_infer_op:{op}")


if __name__ == "__main__":
    op = sys.argv[1]
    predict = handler(op)
    meta_path = Path("/inputs/metadata.json")
    crop_meta: dict[str, dict[str, Any]] = (
        json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    )
    answers: dict[str, list[Any]] = {}
    for path in sorted(Path("/inputs").glob("*.png")):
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
        answers[path.stem] = [
            answer,
            round((time.perf_counter() - start) * 1000, 4),
            error,
        ]
    Path("/out/results.json").write_text(json.dumps(answers, allow_nan=False), encoding="utf-8")
