"""Descriptive synthetic controls. Never grant a confirmation or repair digits."""

import json
import math
from collections import Counter
from io import BytesIO
from statistics import median

from PIL import Image

from adapters.wire import encode, require, sha
from tools.learning.store import publish

from .agent import controls
from .isolate import HERE, ROOT, TESS, isolated
from .synthetic import png


def overlap(a, b):
    if not a or not b:
        return 0
    area = lambda r: (r[2] - r[0]) * (r[3] - r[1])
    inter = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(
        0, min(a[3], b[3]) - max(a[1], b[1])
    )
    return inter / (area(a) + area(b) - inter)


def flag(prob):
    if prob is None:
        return None
    return True if prob >= 0.8 else False if prob <= 0.2 else None


def inspect(text, *warnings):
    if not text or any(p is None or p != ("," in text) for p in warnings):
        return None
    return text


def score(labels, answers, addresses):
    c = Counter(
        assigned=len(labels),
        correct=0,
        wrong=0,
        gap=0,
        unsafe=0,
        abstained=0,
        confirmed=0,
    )
    for k, target in labels.items():
        value = answers.get(k)
        if k not in answers or (value is None and not addresses.get(k, False)):
            c["gap"] += 1
        elif target is None:
            c["abstained" if value is None else "unsafe"] += 1
        elif value is None:
            c["gap"] += 1
        elif value == target and addresses[k]:
            c["correct"] += 1
        else:
            c["wrong"] += 1
    c["whole"] = c["correct"] + c["abstained"]
    c["review"] = c["gap"] + c["abstained"]
    return dict(c)


def execute_batch(root, operation, files, inputs, tag):
    folder = root / "measurements" / tag
    folder.parent.mkdir(exist_ok=True)
    mounts = [(p, "/model/" + name) for name, p in files.items()] + [
        (inputs, "/inputs")
    ]
    if operation in ("page", "line", "contrast"):
        mounts.extend(
            [
                (TESS / "bin/tesseract", "/tess/bin/tesseract"),
                (TESS / "lib", "/tess/lib"),
            ]
        )
    metrics = isolated("infer.py", operation, folder, mounts)
    answers = json.loads((folder / "results.json").read_bytes())
    require(set(answers) == {p.stem for p in inputs.iterdir()}, "coverage")
    metrics["failures"] = Counter(v[2] for v in answers.values() if v[2])
    times = sorted(row[1] for row in answers.values())
    if times:
        metrics.update(
            n=len(times),
            p50_ms=median(times),
            p95_ms=times[math.ceil(0.95 * len(times)) - 1],
        )
    return {k: v[0] for k, v in answers.items() if not v[2]}, metrics


def benchmark(root, examples, registry, models):
    protocol = json.loads((HERE / "protocol.json").read_bytes())
    rows = {r["address"]["original"]: r for r in examples.probe}
    require(len(rows) == protocol["probe"]["holdout"], "probe size")
    pages = publish(
        root / "probe", "pages", {k + ".png": r["raw"] for k, r in rows.items()}
    )
    crops = publish(
        root / "probe",
        "crops",
        {k + ".png": examples.resolve(r["address"]) for k, r in rows.items()},
    )
    costs = {}

    def run(tag, engine, mode, folder=crops):
        print("measure", tag, flush=True)
        files = registry.resolve(models[engine])[1] if engine else {}
        answers, costs[tag] = execute_batch(root, mode, files, folder, tag)
        if engine:
            registry.resolve(models[engine])
        return answers

    ok = {k: True for k in rows}
    addresses = {}
    readings = {}
    detection = {}
    derived = {}
    geometries = {}
    for mode in ("ink", "detect"):
        boxes = run(mode, mode if mode == "detect" else None, mode, pages)
        geometries[mode] = boxes
        addressed = {
            k: overlap(boxes[k], r["expected"]) >= 0.5 for k, r in rows.items()
        }
        detection[mode] = {
            "hits": sum(addressed.values()),
            "missing": sum(b is None for b in boxes.values()),
            "assigned": len(rows),
            "wrong": sum(not addressed[k] and b is not None for k, b in boxes.items()),
        }
        segments = {}
        for k, r in rows.items():
            if b := boxes[k]:
                x, y, right, bottom = b
                crop = (
                    max(0, x - 6),
                    max(0, y - 6),
                    min(256, right + 6),
                    min(112, bottom + 6),
                )
                segments[k + ".png"] = png(Image.open(BytesIO(r["raw"])).crop(crop))
        if mode == "detect":
            for check in ("rule", "litert", "keras"):
                derived[check] = (
                    run(
                        mode + "+" + check,
                        None if check == "rule" else check,
                        check,
                        publish(root / "probe", mode, segments),
                    )
                    if segments
                    else {}
                )
        for engine in ("recognize", "best", "numbers"):
            tag = mode + "+" + engine
            addresses[tag] = addressed
            readings[tag] = (
                run(
                    tag,
                    engine,
                    "recognize" if engine == "recognize" else "line",
                    publish(root / "probe", mode, segments),
                )
                if segments
                else {}
            )
        if mode == "detect":
            readings["shared-miss"] = {}
            addresses["shared-miss"] = {k: False for k in rows}
    for name in ("e05", "best", "numbers", "integer", "recognize", "contrast"):
        readings[name] = run(
            name,
            "best" if name == "contrast" else name,
            name if name in ("recognize", "contrast") else "line",
        )
    readings["best6"] = run("best6", "best", "page")
    signs = {
        name: run(name, None if name == "rule" else name, name)
        for name in ("rule", "keras", "litert")
    }
    difference = max(abs(signs["litert"][k] - signs["keras"][k]) for k in rows)
    require(difference < 1e-4, "conversion mismatch")
    for origin in ("best", "numbers", "detect+numbers"):
        for method, probs in (
            derived if origin.startswith("detect+") else signs
        ).items():
            name = origin + "+" + method
            readings[name] = {
                k: inspect(value, flag(probs[k]))
                for k, value in readings[origin].items()
                if k in probs
            }
            addresses[name] = addresses.get(origin, ok)
    readings["agreement"] = {
        k: v if v == readings["recognize"][k] else None
        for k, v in readings["numbers"].items()
    }
    require(inspect("08", True) is None and inspect("0,8", None) is None, "repair")
    trace = {
        "readings": readings,
        "signs": signs,
        "addresses": addresses,
        "boxes": geometries,
        "detected_signs": derived,
    }
    publish(root, "observations", {"trace.json": encode(trace)})
    # Synthetic evaluator sees labels only after the responses are frozen.
    labels = {k: r["truth"] for k, r in rows.items()}
    binary = {k: ("," in v) if v else None for k, v in labels.items()}
    subsets = {"all": labels}
    for feature in ("variant", "kind"):
        for subgroup in sorted({r[feature] for r in rows.values()}):
            subsets[subgroup] = {
                k: v for k, v in labels.items() if rows[k][feature] == subgroup
            }

    def breakdown(truth, answers, valid):
        return {
            name: score({k: truth[k] for k in subset}, answers, valid)
            for name, subset in subsets.items()
        }

    scored = {
        tag: breakdown(labels, result, addresses.get(tag, ok))
        for tag, result in readings.items()
    }
    comma = {
        tag: breakdown(binary, {k: flag(v) for k, v in result.items()}, ok)
        for tag, result in signs.items()
    }
    mock = controls(
        root,
        {
            k: ((crops / (k + ".png")).read_bytes(), v)
            for k, v in readings["best"].items()
        },
    )
    chains = {}
    for tag in scored:
        if tag == "shared-miss":
            continue
        parts = ["numbers", "recognize"] if tag == "agreement" else tag.split("+")
        if parts[0] in ("ink", "detect"):
            parts = [parts[0], parts[0] + "+" + parts[1]] + [
                parts[0] + "+" + tail for tail in parts[2:]
            ]
        if all(x in costs for x in parts):
            chains[tag] = {
                "steps": parts,
                "batch_wall_s": round(sum(costs[x]["wall_s"] for x in parts), 5),
                "cpu_ms_per_page": round(
                    sum(costs[x]["cpu_s"] for x in parts) * 1000 / len(rows), 3
                ),
                "peak_worker_kib": max(costs[x]["peak_kib"] for x in parts),
                "review_fraction": scored[tag]["all"]["review"] / len(rows),
                "human_cost": None,
            }
    return {
        "chains": chains,
        "study": sha(protocol),
        "admission": sha((ROOT / "tools/eval/protocol.json").read_bytes()),
        "trace": sha(trace),
        "pages": len(rows),
        "locations": detection,
        "lexemes": scored,
        "comma": comma,
        "lite_error": difference,
        "resources": costs,
        "agent": mock,
        "disagree": sum(
            readings["numbers"][k] != readings["recognize"][k] for k in rows
        ),
        "confirmed": 0,
        "production": False,
    }
