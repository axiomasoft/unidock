"""Supervisor for the authorized synthetic experiment. Does not read the regression corpus."""

import json
import os
import tempfile
from pathlib import Path

from adapters.wire import encode, require, sha
from tests.migration.recovery import Witness
from adapters.ocr.engines.tess_profile import select
from tools.learning.registry import Registry
from tools.learning.store import publish

from .benchmark import benchmark
from .catalog import build
from .controls import exercise
from .isolate import HERE, ROOT, WORK, train
from .synthetic import PROCESSORS, Examples


def setup(root):
    witness = Witness(root / "revoke", root / "heads", "synthetic-08")
    examples = Examples(root / "originals", witness)
    authority = examples.authority
    datasets = {}
    summary = {}
    for purpose, processor in [("general", p) for p in PROCESSORS] + [
        ("agelto", "scale")
    ]:
        args = root / "datasets", purpose, processor, examples.resolve
        try:
            authority.export(*args, interrupt=True)
        except InterruptedError:
            pass
        else:
            raise AssertionError("missing failure")
        folder, skipped = authority.export(*args)
        require(authority.export(*args)[0] == folder, "replay")
        manifest = authority.open(folder)
        datasets[folder.name] = folder
        summary[processor] = {
            "id": folder.name,
            "rows": len(manifest["rows"]),
            "skipped": skipped,
            "manifest_bytes": len(encode(manifest)),
            "materialized_bytes": sum(p.stat().st_size for p in folder.glob("*.png")),
        }
    publish(
        root,
        "provenance",
        {
            "permissions.json": encode(examples.permissions),
            "origins.json": encode(examples.origins),
            "reviews.json": encode(examples.records),
        },
    )
    return examples, Registry(root / "models", authority, datasets), summary


def fit(root, examples, registry, summary):
    base = select("best")
    base.check()
    runs = {}
    for processor, branch in zip(PROCESSORS, ["numbers", "comma"], strict=True):
        dataset = registry.datasets[summary[processor]["id"]]
        registry.authority.open(dataset)
        output = root / "checkpoints" / processor
        output.parent.mkdir(exist_ok=True)
        print("training", processor, flush=True)
        metrics = train(branch, dataset, output, base.model("rus").path)
        registry.authority.open(dataset)
        files = (
            [
                "numbers_checkpoint",
                "numbers.traineddata",
                "integer.traineddata",
                "numbers.lstm",
                "numbers-out.lstm",
            ]
            if branch == "numbers"
            else [
                "initial.keras",
                "checkpoint.keras",
                "inference.keras",
                "comma.tflite",
                "fingerprints.json",
            ]
        )
        run = {
            "processor": processor,
            "dataset": dataset.name,
            "seed": 20261224,
            "metrics": metrics,
            "artifacts": {k: sha((output / k).read_bytes()) for k in files},
            "source": sha((HERE / "train.py").read_bytes()),
            "requirements": sha((HERE / "requirements.txt").read_bytes()),
            "parameters": json.loads((HERE / "protocol.json").read_bytes())["train"][
                "tesseract" if branch == "numbers" else "keras"
            ],
        }
        if branch == "comma":
            run["weights"] = json.loads((output / "fingerprints.json").read_bytes())
        else:
            run["start_sha"] = base.model("rus").sha
        runs[processor] = run
        publish(root / "runs", sha(run), {"run.json": encode(run)})
    base.check()
    return runs


def main():
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(dir=WORK, prefix="trial-"))
    print(root, flush=True)
    frozen = {
        f: sha((HERE / f).read_bytes())
        for f in (
            "train.py",
            "infer.py",
            "features.py",
            "benchmark.py",
            "synthetic.py",
            "protocol.json",
            "catalog.py",
            "controls.py",
            "agent.py",
            "isolate.py",
            "requirements.txt",
        )
    }
    frozen["E10"] = sha((ROOT / "tools/eval/protocol.json").read_bytes())
    publish(root, "frozen", {"files.json": encode(frozen)})
    examples, registry, summary = setup(root)
    print(summary, flush=True)
    runs = fit(root, examples, registry, summary)
    print("training complete", flush=True)
    (root / "training.json").write_bytes(encode({"runs": runs, "datasets": summary}))

    models = build(registry, runs, root)
    measured = benchmark(root, examples, registry, models)
    controls = exercise(root, examples, registry, models)
    require(
        all(v == sha((HERE / f).read_bytes()) for f, v in frozen.items() if f != "E10"),
        "changed program",
    )
    require(measured["admission"] == frozen["E10"], "changed protocol")
    data = {
        "frozen": frozen,
        "registry": {k: vars(v) for k, v in models.items()},
        "runs": runs,
        "sets": summary,
        "groups": examples.groups,
        "controls": controls,
        "comparison": measured,
        "bytes": {
            p.name: sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
            for p in root.iterdir()
            if p.is_dir()
        },
    }
    (root / "trial.json").write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    print("PASS", root / "trial.json", sha((root / "trial.json").read_bytes()))


if __name__ == "__main__":
    main()
