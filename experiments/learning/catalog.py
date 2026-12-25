"""Build the closed trial catalog. Reading variants are distinct from training inputs."""

from adapters.wire import sha
from adapters.ocr.engines.tess_profile import select, verify

from .isolate import E05, HERE, ROOT
from .synthetic import PROCESSORS


def build(registry, runs, root):
    models = {}

    def add(key, engine, task, files, op, mode, lineage, source, parents=(), run=None):
        contract = {
            "operation": op,
            "input": "RGB8",
            "schema": 1,
            "output": {"read": "lexeme", "locate": "box", "comma": "probability"}[op],
            "language": ("eng" if task == "eng-general" else "rus")
            if engine == "tesseract"
            else None,
            "dpi": 300 if engine == "tesseract" else None,
            "preprocessing": mode,
            "psm": 7 if engine == "tesseract" else None,
            "program": sha(
                [(HERE / f).read_text() for f in ("infer.py", "features.py")]
            ),
            "dependencies": sha((HERE / "requirements.txt").read_bytes()),
            "gpu": False,
            "cpu_ms": 3000,
            "memory_mib": {"keras": 1024, "recognize": 384, "detect": 384}.get(
                mode, 192
            ),
            "usd8": 0,
        }
        models[key] = registry.register(
            engine,
            task,
            files,
            contract,
            lineage,
            "Apache-2.0"
            if engine == "tesseract"
            else "unverified-redistribution"
            if engine == "paddleocr"
            else "private-synthetic-trial",
            source,
            parents,
            run,
        )

    for name in ("best", "e05"):
        profile = select(name)
        profile.check()
        model = profile.model("rus")
        add(
            name,
            "tesseract",
            "rus-general",
            {"reader.traineddata": model.path.read_bytes()},
            "read",
            "line",
            "tesseract-lstm",
            profile.revision,
        )
        english = profile.model("eng")
        add(
            name + "-eng",
            "tesseract",
            "eng-general",
            {"reader.traineddata": english.path.read_bytes()},
            "read",
            "line",
            "tesseract-lstm",
            profile.revision,
        )
    upstream = ROOT / "engines/tesseract/control.lock"
    lock = {p: h for h, p in (s.split() for s in upstream.read_text().splitlines())}
    for task, mode, kind in [
        ("detection", "detect", "det"),
        ("recognition", "recognize", "rec"),
    ]:
        source = "PP-OCRv6_small_" + kind
        files = {}
        for filename in ["inference.yml", "inference.onnx"]:
            path = f"models/{source}/{filename}"
            files[filename] = verify(E05 / path, lock[path]).read_bytes()
        add(
            mode,
            "paddleocr",
            task,
            files,
            "locate" if kind == "det" else "read",
            mode,
            "paddleocr-v6",
            source,
        )
    tess, keras = PROCESSORS
    for name in ("numbers", "integer"):
        model = root / "checkpoints" / tess / (name + ".traineddata")
        raw = verify(model, runs[tess]["artifacts"][model.name]).read_bytes()
        add(
            name,
            "tesseract",
            "numbers",
            {"reader.traineddata": raw},
            "read",
            "line",
            "tesseract-lstm",
            sha(runs[tess]),
            [models["best"]],
            runs[tess],
        )
    for name, file, alias in [
        ("keras", "inference.keras", "reader.keras"),
        ("litert", "comma.tflite", "reader.tflite"),
    ]:
        model = root / "checkpoints" / keras / file
        add(
            name,
            "tensorflow",
            "decimal-separator",
            {alias: verify(model, runs[keras]["artifacts"][file]).read_bytes()},
            "comma",
            name,
            "comma-cnn",
            sha(runs[keras]),
            [models["keras"]] if name == "litert" else [],
            runs[keras],
        )
    return models
