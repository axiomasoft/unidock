"""One synthetic batch schedule, repeat under the same grants, then withdraw."""

import json
import os
import uuid
from collections import Counter
from pathlib import Path

from PIL import ImageOps

from adapters.wire import encode, require, sha
from adapters.ocr.engines.tess_profile import select
from ops.scratch import Scratch
from tests.migration.recovery import unavailable
from tools.learning.registry import Registry
from tools.learning.selection import partition
from tools.learning.store import publish

from .benchmark import execute_batch, flag, inspect, score
from .catalog import build
from .cells import STUDY, CellLedger, cells, components, evaluate
from .cycle import render
from .isolate import HERE, ROOT
from .synthetic import PROCESSORS, png
from .trial import fit


def program():
    names = (
        "cell_cycle.py",
        "cells.py",
        "cycle.py",
        "trial.py",
        "train.py",
        "infer.py",
        "synthetic.py",
        "catalog.py",
        "isolate.py",
        "benchmark.py",
        "features.py",
        "protocol.json",
        "requirements.txt",
    )
    return {f: sha((HERE / f).read_bytes()) for f in names}


def images(work, tag, rows, prepared=False):
    data = {}
    for r in rows:
        key = r["address"]["crop_sha"]
        crop = r["crop"]
        require(key == sha(png(crop)), "wrong pixels")
        if prepared:
            crop = ImageOps.autocontrast(crop.convert("L")).convert("RGB")
        data[key + ".png"] = png(crop)
    require(len(data) == len(rows), "duplicate crop")
    return publish(work, tag, data)


def snapshot(root, registry, ledger):
    summary = {}
    for processor in PROCESSORS:
        folder, skipped = ledger.authority.export(
            root / "datasets", "general", processor, ledger.resolve
        )
        manifest = ledger.authority.open(folder)
        registry.datasets[folder.name] = folder
        summary[processor] = {
            "id": folder.name,
            "rows": len(manifest["rows"]),
            "skipped": skipped,
        }
    return summary


def enroll(root, work, registry, ledger, costs, batch):
    base = select("best")
    base.check()
    model = base.model("rus")
    for epoch in (1, 2):
        tag = f"observe-{epoch}"
        rows = list(cells("train", epoch, batch))
        files = {"reader.traineddata": model.path}
        inputs = images(work, tag, rows)
        observed, costs[tag] = execute_batch(work, "line", files, inputs, tag)
        base.check()
        for row in rows:
            text = observed.get(row["address"]["crop_sha"])
            require(ledger.collect(row, text, model.sha), "duplicate")
            require(not ledger.collect(row, text, model.sha), "replay")
    sets = snapshot(root, registry, ledger)
    require(
        all(v["rows"] == 192 and not v["skipped"] for v in sets.values()), "selection"
    )
    return sets


def repeat_training(work, registry, ledger, sets):
    attempts = []
    for name in ("first", "repeat"):
        folder = work / name
        folder.mkdir()
        attempts.append(fit(folder, ledger, registry, sets))
    a, b = attempts
    for p in PROCESSORS:
        require(a[p]["dataset"] == b[p]["dataset"], "dataset drift")
    t, k = PROCESSORS
    require(a[t]["artifacts"] == b[t]["artifacts"], "LSTM drift")
    require(a[k]["weights"] == b[k]["weights"], "CNN drift")
    require(
        a[k]["artifacts"]["comma.tflite"] == b[k]["artifacts"]["comma.tflite"],
        "LiteRT drift",
    )
    return attempts


def measure(work, registry, models, groups, costs):
    rows = groups["cells"] + groups["legacy"]
    raw = images(work, "probe", rows)
    prepared = images(work, "prepared", rows, True)

    def read(engine, mode, tag, inputs=raw):
        print("read", tag, flush=True)
        files = registry.resolve(models[engine])[1] if engine else {}
        out, costs[tag] = execute_batch(work, mode, files, inputs, tag)
        if engine:
            registry.resolve(models[engine])
        return out

    answers = {m: read(m, "line", m) for m in ("best", "e05", "numbers", "integer")}
    for m in ("best", "numbers"):
        answers[m + "-contrast"] = read(m, "line", m + "-contrast", prepared)
    answers["paddle"] = read("recognize", "recognize", "paddle")
    prob = {"rule": read(None, "rule", "rule")}
    for m in ("keras", "litert"):
        prob[m] = read(m, m, m)
    keys = {r["address"]["crop_sha"] for r in rows}
    require(prob["litert"].keys() == prob["keras"].keys() == keys, "coverage")
    diff = max(abs(prob["keras"][k] - prob["litert"][k]) for k in keys)
    require(diff < 1e-4, "conversion")
    for method in ("rule", "litert"):
        answers["numbers+" + method] = {
            k: inspect(v, flag(prob[method].get(k)))
            for k, v in answers["numbers"].items()
        }
    results = {}
    for name, subset in groups.items():
        labels = {r["address"]["crop_sha"]: r["truth"] for r in subset}
        scores = {m: evaluate(subset, v, answers["best"]) for m, v in answers.items()}
        binary = {k: "," in v for k, v in labels.items()}
        valid = dict.fromkeys(labels, True)
        comma = {
            m: score(binary, {k: flag(v) for k, v in values.items()}, valid)
            for m, values in prob.items()
        }
        results[name] = {
            "probe": sha(labels),
            "readings": scores,
            "comma": comma,
            "components": {
                method: components(subset, values) for method, values in answers.items()
            },
        }
    return results, {"readings": answers, "probabilities": prob}, diff, raw


def withdraw(root, work, registry, ledger, models, costs, raw, baseline):
    issue = next(
        k for k, row in sorted(ledger.records.items()) if row["reason"] != "exact"
    )
    blocked = {}
    for processor in PROCESSORS:
        grant = sha([issue, "general", processor])
        ledger.journal.append("grant.revoked", grant, ledger.permissions[grant])
        blocked[processor] = registry.impacted(grant, models)
        for tag in blocked[processor]:
            unavailable(
                "expired or revoked", lambda tag=tag: registry.resolve(models[tag])
            )
    clean = snapshot(root, registry, ledger)
    require(
        all(
            x["rows"] == 191 and x["skipped"] == {"expired or revoked": 1}
            for x in clean.values()
        ),
        "withdrawal",
    )
    files = registry.resolve(models["best"])[1]
    result, costs["rollback"] = execute_batch(work, "line", files, raw, "rollback")
    require(result == baseline, "rollback drift")
    return {"blocked": blocked, "remaining": clean, "rollback": "best"}


def run(root, work):
    frozen = program()
    ledger = CellLedger(root)
    registry = Registry(root / "models", ledger.authority, {})
    groups = {"legacy": list(render("probe", 0)), "cells": list(cells("probe", 0))}
    legacy = json.loads((ROOT / "target/reports/learning.json").read_bytes())
    require(
        sha({r["address"]["crop_sha"]: r["truth"] for r in groups["legacy"]})
        == legacy["probe"],
        "legacy probe",
    )
    for rows in groups.values():
        for r in rows:
            require(ledger.collect(r, None, None), "probe duplicate")
    costs = {}
    batch = uuid.uuid4().hex
    previous = json.loads((ROOT / "target/reports/learning-cells.json").read_bytes())
    for name, rows in groups.items():
        require(
            sha({r["address"]["crop_sha"]: r["truth"] for r in rows})
            == previous["results"][name]["probe"],
            "changed control",
        )
    sets = enroll(root, work, registry, ledger, costs, batch)
    require(
        all(v["id"] != previous["sets"][k]["id"] for k, v in sets.items()),
        "population replay",
    )
    first, repeat = repeat_training(work, registry, ledger, sets)
    models = build(registry, first, work / "first")
    results, trace, diff, raw = measure(work, registry, models, groups, costs)
    withdrawal = withdraw(
        root, work, registry, ledger, models, costs, raw, trace["readings"]["best"]
    )
    publish(
        root,
        "provenance",
        {
            "reviews.json": encode(ledger.records),
            "permissions.json": encode(ledger.permissions),
            "origins.json": encode(ledger.origins),
            "trace.json": encode(trace),
            "probes.json": encode(
                {
                    name: [{"address": r["address"], "truth": r["truth"]} for r in rows]
                    for name, rows in groups.items()
                }
            ),
        },
    )
    require(program() == frozen, "program changed")
    return {
        "study": STUDY,
        "population": batch,
        "synthetic": True,
        "release": False,
        "training": frozen,
        "external_calls": 0,
        "versions": {k: vars(v) for k, v in models.items()},
        "families": partition(ledger.origins),
        "sets": sets,
        "observations": Counter(r["reason"] for r in ledger.records.values()),
        "runs": first,
        "repeat": repeat,
        "trace": sha(trace),
        "results": results,
        "conversion_max_error": diff,
        "resources": costs,
        "withdrawal": withdrawal,
        "retained_bytes": sum(f.stat().st_size for f in root.rglob("*") if f.is_file()),
    }


if __name__ == "__main__":
    os.umask(0o077)
    root = ROOT / "target/18/learning-cells" / uuid.uuid4().hex
    root.mkdir(parents=True)
    print(root, flush=True)
    with Scratch() as folder:
        report = run(root, Path(folder))
    (root / "summary.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n"
    )
    print("PASS", root / "summary.json")
