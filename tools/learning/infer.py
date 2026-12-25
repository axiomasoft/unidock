"""One engine and operation per CPU process. Input filenames are opaque content hashes."""

import io
import json
import subprocess
import sys
import time
from pathlib import Path

from PIL import Image, ImageOps

MODEL = Path("/model")


def rule(im):
    # Bottom of an isolated punctuation component relative to the median digit baseline.
    mask = im.convert("L").point(lambda x: 255 if x < 125 else 0)
    ranges = []
    start = None
    for i, used in enumerate(mask.getprojection()[0] + [0]):
        if used and start is None:
            start = i
        if not used and start is not None:
            _left, top, _right, bottom = mask.crop((start, 0, i, im.height)).getbbox()
            ranges.append((bottom - top, bottom))
            start = None
    if not ranges:
        return None
    h = max(r[0] for r in ranges)
    digits = sorted(y for height, y in ranges if height > h * 0.7)
    if len(digits) < 2:
        return None
    baseline = digits[len(digits) // 2]
    return int(any(y >= baseline + 2 and height < h * 0.6 for height, y in ranges))


def onnx():
    import onnxruntime as rt

    options = rt.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    model = rt.InferenceSession(
        str(MODEL / "inference.onnx"), options, providers=["CPUExecutionProvider"]
    )
    name = model.get_inputs()[0].name
    return lambda x: model.run(None, {name: x.astype("float32")})[0]


def detection():
    import numpy as np

    run = onnx()

    def locate(im):
        # The trial pages have a single line. Return the envelope of the DB probability map.
        pixels = np.asarray(im.resize((512, 224)))[:, :, ::-1] / 255.0
        x = (pixels - [0.485, 0.456, 0.406]) / [0.229, 0.224, 0.225]
        mask = run(x.transpose(2, 0, 1)[None]).squeeze()
        y, x = np.where(mask > 0.3)
        if len(y) < 8:
            return None
        return [
            max(0, int(x.min() * im.width / mask.shape[1]) - 9),
            max(0, int(y.min() * im.height / mask.shape[0]) - 9),
            min(im.width, int((x.max() + 1) * im.width / mask.shape[1]) + 9),
            min(im.height, int((y.max() + 1) * im.height / mask.shape[0]) + 9),
        ]

    return locate


def recognition():
    import numpy as np
    import yaml

    run = onnx()
    chars = (
        [""]
        + yaml.safe_load((MODEL / "inference.yml").read_bytes())["PostProcess"][
            "character_dict"
        ]
        + [" "]
    )

    def recognize(im):
        w = min(320, round(im.width * 48 / im.height))
        x = np.zeros((1, 3, 48, 320), dtype=np.float32)
        x[0, :, :, :w] = (
            np.asarray(im.resize((w, 48)))[:, :, ::-1].transpose(2, 0, 1) / 127.5
        ) - 1.0
        pred = run(x)[0]
        if pred.shape[1] != len(chars):
            raise ValueError((pred.shape, len(chars)))
        labels = pred.argmax(1)
        return (
            "".join(
                chars[c]
                for i, c in enumerate(labels)
                if c and (i == 0 or c != labels[i - 1])
            ).strip()
            or None
        )

    return recognize


def handler(op):
    if op == "rule":
        return rule
    if op == "ink":
        return lambda im: (
            im.convert("L").point(lambda x: 255 if x < 125 else 0).getbbox()
        )
    if op == "detect":
        return detection()
    if op == "recognize":
        return recognition()
    if op in ("line", "page", "contrast"):

        def ocr(im):
            if op == "contrast":
                im = ImageOps.autocontrast(im.convert("L")).resize(
                    (im.width * 2, im.height * 2)
                )
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="PPM")
            p = subprocess.run(
                [
                    "tesseract",
                    "stdin",
                    "stdout",
                    "--tessdata-dir",
                    "/model",
                    "-l",
                    "reader",
                    "--dpi",
                    "300",
                    "--psm",
                    "6" if op == "page" else "7",
                ],
                check=True,
                input=buf.getvalue(),
                stdout=subprocess.PIPE,
                timeout=10,
            )
            return p.stdout.decode().strip() or None

        return ocr
    from features import tensor

    if op == "keras":
        import tensorflow as tf

        model = tf.keras.models.load_model(MODEL / "reader.keras", compile=False)
        return lambda im: float(model(tensor(im)[None], training=False).numpy()[0, 0])
    if op == "litert":
        from ai_edge_litert.interpreter import Interpreter

        model = Interpreter(model_path=str(MODEL / "reader.tflite"), num_threads=1)
        model.allocate_tensors()
        inp = model.get_input_details()[0]
        output = model.get_output_details()[0]

        def score(im):
            model.set_tensor(inp["index"], tensor(im)[None])
            model.invoke()
            return float(model.get_tensor(output["index"])[0, 0])

        return score
    raise ValueError("unsupported")


if __name__ == "__main__":
    predict = handler(sys.argv[1])
    answers = {}
    for path in sorted(Path("/inputs").glob("*.png")):
        start = time.perf_counter()
        with Image.open(path) as im:
            error = None
            try:
                answer = predict(im.convert("RGB"))
            except subprocess.CalledProcessError as exc:
                answer, error = None, f"reader_exit_{exc.returncode}"
            except subprocess.TimeoutExpired:
                answer, error = None, "timeout"
        answers[path.stem] = [
            answer,
            round((time.perf_counter() - start) * 1000, 4),
            error,
        ]
    Path("/out/results.json").write_text(json.dumps(answers, allow_nan=False))
