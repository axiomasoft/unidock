"""Entrypoint in a private mount namespace. Only one admitted set is visible."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

BASE = Path("/data")
OUT = Path("/out")
SEED = 20261224


def examples(processor):
    manifest = json.loads((BASE / "manifest.json").read_bytes())
    if manifest["processor"] != processor or not manifest.get("purpose"):
        raise ValueError("scope")
    for row in manifest["rows"]:
        if row["split"] != "train":
            continue
        image = BASE / row["file"]
        if hashlib.sha256(image.read_bytes()).hexdigest() != row["target"]["crop_sha"]:
            raise ValueError("integrity")
        yield image, row["label"]


def run(*args, stdout=None):
    subprocess.run(args, cwd=OUT, check=True, stdout=stdout, timeout=100)


def numbers():
    # Keep rus's alphabet and recoder. Only line boxes come from pinned tesstrain.
    source = "/base/rus.traineddata"
    run("combine_tessdata", "-e", source, "numbers.lstm")
    rows = []
    for i, (image, text) in enumerate(examples("tesseract-numbers")):
        name = f"line{i:03}"
        (OUT / (name + ".png")).write_bytes(image.read_bytes())
        image = OUT / (name + ".png")
        (OUT / (name + ".gt.txt")).write_text(text + "\n")
        with (OUT / (name + ".box")).open("wb") as box:
            run(
                sys.executable,
                "/box.py",
                "-i",
                image,
                "-t",
                name + ".gt.txt",
                stdout=box,
            )
        run("tesseract", image, name, "-l", "rus", "--psm", "7", "lstm.train")
        rows.append(name + ".lstmf")
    (OUT / "list.train").write_text("\n".join(rows) + "\n")
    run(
        "lstmtraining",
        "--continue_from",
        "numbers.lstm",
        "--traineddata",
        source,
        "--model_output",
        "numbers",
        "--train_listfile",
        "list.train",
        "--max_iterations",
        "160",
        "--max_image_MB",
        "64",
        "--learning_rate",
        "0.0001",
        "--target_error_rate",
        "0",
        "--sequential_training",
    )
    for name, args in [("numbers", []), ("integer", ["--convert_to_int"])]:
        run(
            "lstmtraining",
            "--stop_training",
            "--continue_from",
            "numbers_checkpoint",
            "--traineddata",
            source,
            "--model_output",
            name + ".traineddata",
            *args,
        )
        run("combine_tessdata", "-e", name + ".traineddata", name + "-out.lstm")
    if (OUT / "numbers.lstm").read_bytes() == (OUT / "numbers-out.lstm").read_bytes():
        raise ValueError("no LSTM change")


def comma():
    import numpy as np
    import tensorflow as tf
    from features import tensor
    from PIL import Image

    tf.keras.utils.set_random_seed(SEED)
    tf.config.experimental.enable_op_determinism()
    x, y = zip(
        *[
            (tensor(Image.open(p)), float("," in text))
            for p, text in examples("keras-comma")
        ],
        strict=True,
    )
    x, y = np.array(x), np.array(y, dtype=np.float32)
    l = tf.keras.layers
    model = tf.keras.Sequential(
        [
            l.Input((32, 112, 1)),
            l.Conv2D(8, 3, activation="relu"),
            l.MaxPooling2D(),
            l.Conv2D(12, 3, activation="relu"),
            l.MaxPooling2D(),
            l.Flatten(),
            l.Dense(24, activation="relu"),
            l.Dense(1, activation="sigmoid"),
        ]
    )
    model.compile(optimizer="adam", loss="binary_crossentropy")

    def fingerprint():
        return hashlib.sha256(
            b"".join(a.tobytes() for a in model.get_weights())
        ).hexdigest()

    before = fingerprint()
    model.save(OUT / "initial.keras")
    rng = np.random.default_rng(SEED)
    for _ in range(24):
        n_batches = max(1, min(12, len(y)))
        for batch in np.array_split(rng.permutation(len(y)), n_batches):
            model.train_on_batch(x[batch], y[batch])
    if before == fingerprint():
        raise ValueError("no Keras change")
    model.save(OUT / "checkpoint.keras")
    read = tf.keras.models.load_model(OUT / "checkpoint.keras", compile=False)
    read.save(OUT / "inference.keras")
    (OUT / "fingerprints.json").write_text(json.dumps([before, fingerprint()]))
    (OUT / "comma.tflite").write_bytes(
        tf.lite.TFLiteConverter.from_keras_model(model).convert()
    )


def tsr_edges():
    from tsr_edge_trainer import run_cli_from_dataset

    run_cli_from_dataset(BASE, OUT)


if __name__ == "__main__":
    {"numbers": numbers, "comma": comma, "tsr_edges": tsr_edges}[sys.argv[1]]()
