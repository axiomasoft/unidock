"""Periodic synthetic-only shadow training. No argument accepts a source or a label."""

import json
import os
import random
import uuid
from collections import Counter
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from adapters.wire import encode, require, sha
from adapters.ocr.engines.tess_profile import select, verify
from ops.scratch import Scratch
from tests.migration.recovery import Witness
from tools.learning.registry import Registry
from tools.learning.selection import Authority, partition
from tools.learning.store import publish

from .benchmark import execute_batch
from .isolate import E05, HERE, ROOT, train
from .synthetic import FONTS, SEED, Examples, png, source

PROCESSOR = "tesseract-numbers"
BATCH = 96


def render(split, epoch):
    """Fixed disjoint font families as in 08. No regression documents or old crops."""
    for name in FONTS[split]:
        font = Path("/usr/share/fonts/truetype") / (name + ".ttf")
        family = "synthetic-08-" + name.split("/")[0]
        rng = random.Random(sha([SEED, "signed-18", name, epoch]))
        for i in range(16 if split == "train" else 24):
            size = rng.randint(18, 30)
            label = ("-" if i % 2 else "") + str(rng.randrange(0, 1000))
            if i % 4 != 2:
                label += "," + f"{rng.randrange(100):02}"
            if i % 3 == 0:
                label += " м"
            # Every crop has generous margins even for the widest font.
            image = Image.new("RGB", (296, 80), "white")
            draw = ImageDraw.Draw(image)
            box = (8, 8, 288, 72)
            face = ImageFont.truetype(str(font), size)
            bounds = draw.textbbox((20, 50), label, font=face, anchor="ls")
            require(
                all(a <= b for a, b in zip(box[:2] + bounds[2:], bounds[:2] + box[2:])),
                "clipped",
            )
            draw.text(
                (20, 50),
                label,
                fill=(40 if i % 3 else 138,) * 3,
                font=face,
                anchor="ls",
            )
            if i % 4 in (0, 1):
                image = image.filter(ImageFilter.GaussianBlur(0.9))
            address, raw = source(image, box, family, "signed-18")
            yield {
                "address": address,
                "raw": raw,
                "truth": label,
                "font_sha": sha(font.read_bytes()),
                "split": split,
                "crop": image.crop(box),
            }


def error(target, value):
    if not value:
        return "missing"
    if value == target:
        return "exact"
    for char, name in (("-", "sign"), (",", "comma"), ("0", "zero"), ("м", "unit")):
        if value.count(char) != target.count(char):
            return name
    return "spacing" if value.replace(" ", "") == target.replace(" ", "") else "other"


class Ledger(Examples):
    def __init__(self, root):
        self.root = root / "originals"
        self.origins = {}
        self.records = {}
        self.permissions = {}
        self.crops = {}
        self.journal = Witness(root / "journal", root / "heads", "signed-18")
        self.authority = Authority(
            self.records, self.permissions, self.origins, self.journal, self.root
        )

    def collect(self, row, observation, method):
        b = row["address"]
        identity = sha([b, row["truth"], row["split"]])
        crop = b["crop_sha"]
        if crop in self.crops:
            require(self.crops[crop] == identity, "conflict or overlap")
            return False
        require(row["split"] in ("train", "probe"), "split")
        require(sha(row["raw"]) == b["original"], "image integrity")
        self.add(b, row["raw"], row["split"])
        partition(self.origins)
        self.crops[crop] = identity
        if row["split"] == "probe":
            return True
        self.label(row, "general", row["truth"], [b], (PROCESSOR,))
        key = sha([b, "general"])
        record = self.records[key]
        record.update(
            reason=error(record["label"], observation),
            observation=observation,
            method=method,
        )
        self.permissions[sha([key, "general", PROCESSOR])]["record"] = sha(record)
        return True

    def snapshot(self, root):
        folder, skipped = self.authority.export(
            root / "datasets", "general", PROCESSOR, self.resolve
        )
        manifest = self.authority.open(folder)
        require(len(manifest["rows"]) == len(manifest["files"]), "inventory")
        return folder, manifest["rows"], skipped


def register(registry, path, source_id, parent=None, run=None):
    return registry.register(
        "tesseract",
        "numbers" if parent else "rus-general",
        {"reader.traineddata": path.read_bytes()},
        {
            "operation": "read",
            "schema": 1,
            "input": "RGB8",
            "output": "lexeme",
            "preprocessing": "line",
            "psm": 7,
            "language": "rus",
            "dpi": 300,
            "memory_mib": 192,
            "cpu_ms": 3000,
            "usd8": 0,
            "gpu": False,
        },
        "tesseract-lstm",
        "Apache-2.0",
        source_id,
        [parent] if parent else [],
        run,
    )


def compare(truth, answers, previous):
    classes = Counter(error(label, answers.get(key)) for key, label in truth.items())
    gains = losses = 0
    for key, label in truth.items():
        now, before = answers.get(key) == label, previous.get(key) == label
        gains += now and not before
        losses += before and not now
    return {
        "assigned": len(truth),
        "errors": classes,
        "gained": gains,
        "lost": losses,
        "delta": gains - losses,
        "confirmed": 0,
    }


def run(root, work):
    profile = select("best")
    profile.check()
    model = profile.model("rus")
    ledger = Ledger(root)
    registry = Registry(root / "models", ledger.authority, {})
    base = register(registry, model.path, profile.revision)
    timings, results, datasets = {}, {}, []
    versions = {"best": base}
    program = {
        name: sha((HERE / name).read_bytes())
        for name in [
            "cycle.py",
            "train.py",
            "infer.py",
            "synthetic.py",
            "isolate.py",
            "protocol.json",
            "requirements.txt",
        ]
    }

    def read(version, inputs, tag):
        print(tag, flush=True)
        files = registry.resolve(version)[1]
        answers, timings[tag] = execute_batch(work, "line", files, inputs, tag)
        registry.resolve(version)
        return answers

    probe = list(render("probe", 0))
    truth = {r["address"]["crop_sha"]: r["truth"] for r in probe}
    for r in probe:
        require(ledger.collect(r, None, None), "duplicate probe")
    crops = publish(
        work, "raw", {r["address"]["crop_sha"] + ".png": png(r["crop"]) for r in probe}
    )
    prepared = publish(
        work,
        "prepared",
        {
            r["address"]["crop_sha"] + ".png": png(
                ImageOps.autocontrast(r["crop"].convert("L")).convert("RGB")
            )
            for r in probe
        },
    )
    previous = read(base, crops, "best")
    baseline = previous
    results["best"] = compare(truth, previous, baseline)
    results["contrast"] = compare(truth, read(base, prepared, "contrast"), baseline)

    control = select("e05")
    control.check()
    e05 = control.model("rus")
    control_files = {"reader.traineddata": e05.path}
    readings, timings["e05"] = execute_batch(work, "line", control_files, crops, "e05")
    control.check()
    results["e05"] = compare(truth, readings, baseline)
    lock = (ROOT / "engines/tesseract/control.lock").read_text().splitlines()
    paddle = {
        Path(p).name: verify(E05 / p, digest)
        for digest, p in (line.split() for line in lock)
        if p.startswith("models/PP-OCRv6_small_rec/")
    }
    readings, timings["paddle"] = execute_batch(
        work, "recognize", paddle, crops, "paddle"
    )
    results["paddle"] = compare(truth, readings, baseline)
    controls = {
        "e05": e05.sha,
        "paddle": {k: sha(p.read_bytes()) for k, p in paddle.items()},
    }

    for epoch in (1, 2):
        tag = f"candidate-{epoch}"
        rows = list(render("train", epoch))
        images = publish(
            work, tag, {r["address"]["crop_sha"] + ".png": png(r["crop"]) for r in rows}
        )
        observed = read(base, images, "observe-" + tag)
        for r in rows:
            answer = observed.get(r["address"]["crop_sha"])
            require(ledger.collect(r, answer, base.version), "duplicate")
            require(not ledger.collect(r, answer, base.version), "replay")
        folder, records, skipped = ledger.snapshot(root)
        require(not skipped and len(records) == epoch * BATCH, "batch")
        registry.datasets[folder.name] = folder
        out = work / ("weights-" + tag)
        print("train", folder.name, flush=True)
        profile.check()
        registry.authority.open(folder)
        timings["train-" + tag] = train("numbers", folder, out, model.path)
        registry.authority.open(folder)
        profile.check()
        run = {
            "processor": PROCESSOR,
            "dataset": folder.name,
            "start_sha": model.sha,
            "program": program,
            "checkpoint": sha((out / "numbers_checkpoint").read_bytes()),
            "parameters": json.loads((HERE / "protocol.json").read_bytes())["train"][
                "tesseract"
            ],
        }
        weights = out / "numbers.traineddata"
        digest = sha(weights.read_bytes())
        require(model.sha != digest, "unchanged")
        version = register(registry, weights, sha(run), base, run)
        versions[tag] = version
        current = read(version, crops, tag)
        results[tag] = dict(
            compare(truth, current, previous),
            delta_best=compare(truth, current, baseline)["delta"],
        )
        previous = current
        datasets.append(
            {
                "tag": tag,
                "dataset": folder.name,
                "rows": len(records),
                "weights": digest,
                "observations": Counter(r["reason"] for r in records),
            }
        )

    # Revoke an actual correction shared by both generations, then verify every dependent route.
    common = registry.authority.open(registry.datasets[datasets[0]["dataset"]])["rows"]
    revoked = next(r["grant"] for r in common if r["reason"] != "exact")
    ledger.journal.append("grant.revoked", revoked, ledger.permissions[revoked])
    affected = registry.impacted(revoked, versions)
    require(set(affected) == set(versions) - {"best"}, "dependency graph")
    for tag in affected:
        try:
            registry.resolve(versions[tag])
        except ValueError as exc:
            require(str(exc) == "expired or revoked", "wrong reason")
        else:
            raise ValueError("revocation bypass")
    clean, kept, rejected = ledger.snapshot(root)
    require(
        len(kept) == len(records) - 1 and all(r["grant"] != revoked for r in kept),
        "withdrawal",
    )
    require(read(base, crops, "rollback") == baseline, "rollback drift")
    publish(
        root,
        "provenance",
        {
            "permissions.json": encode(ledger.permissions),
            "reviews.json": encode(ledger.records),
            "origins.json": encode(ledger.origins),
        },
    )
    require(
        all(
            sha((HERE / name).read_bytes()) == digest
            for name, digest in program.items()
        ),
        "program changed",
    )
    return {
        "study": "signed-18/1",
        "synthetic": True,
        "release": False,
        "training": program,
        "versions": {k: v.version for k, v in versions.items()},
        "parent": model.sha,
        "controls": controls,
        "families": partition(ledger.origins),
        "probe": sha(truth),
        "results": results,
        "resources": timings,
        "datasets": datasets,
        "rollback": "best",
        "withdrawal": {
            "blocked": sorted(affected),
            "rows": len(kept),
            "skipped": rejected,
            "dataset": clean.name,
        },
        "retained_bytes": sum(f.stat().st_size for f in root.rglob("*") if f.is_file()),
    }


if __name__ == "__main__":
    os.umask(0o077)
    root = ROOT / "target/18/learning" / uuid.uuid4().hex
    root.mkdir(parents=True)
    print(root, flush=True)
    with Scratch() as folder:
        report = run(root, Path(folder))
    (root / "summary.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n"
    )
    print("PASS", root / "summary.json")
