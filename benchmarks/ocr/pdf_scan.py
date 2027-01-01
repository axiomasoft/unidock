"""Evaluate saved observations, never send a target to the reader."""

import json
import math
import re
import sys
from collections import Counter
from pathlib import Path

from benchmarks.corpus import ARCHIVE, check, documents, scan
from benchmarks.storage import batch
from tools.progress import report

RUS = re.compile("[а-яёА-ЯЁ]{3,}")
DECIMAL = re.compile(r"[+−-]?[0-9]+,[0-9]+")


def box(word):
    x, y = zip(*word["pdf_pt"], strict=True)
    return min(x), min(y), max(x), max(y)


def overlap(a, b):
    x, y, r, t = a
    u, v, s, z = b
    shared = max(0, min(r, s) - max(x, u)) * max(0, min(t, z) - max(y, v))
    union = (r - x) * (t - y) + (s - u) * (z - v) - shared
    return shared / union if union else 0


def agreement(left, right):
    # Each word on either side can contribute only once.
    counts: Counter[str] = Counter()
    for a, b in zip(left, right, strict=True):
        check(a["anchor"] == b["anchor"], "different anchors")
        available = {i: (w["text"], box(w)) for i, w in enumerate(b["words"])}
        for w in a["words"]:
            text = w["text"]
            kind = "decimal" if DECIMAL.fullmatch(text) else "russian" if RUS.fullmatch(text) else None
            if kind:
                score, i = max(
                    ((overlap(box(w), q), i) for i, (s, q) in available.items() if s == text), default=(0, None)
                )
                if i is not None and score >= 0.5:
                    counts[kind] += 1
                    del available[i]
    return counts


def candidates(pages):
    # Diagnostic upper layer only. No interpretation as a field or table address.
    seen = set()
    for page in pages:
        words = [w["text"].casefold() for w in page["words"]]
        for i in range(len(words)):
            for end in range(i + 1, min(len(words) + 1, i + 10)):
                seen.add("".join("".join(words[i:end]).split()))
    return seen


def measure(directory, doc, targets, items, client, *, standalone_code=None):
    run = json.loads((directory / "run.json").read_bytes())
    check(
        (doc["code"], doc["sha"], len(items), client) == (run["code"], run["sha"], run["pages"], run["client"]), "run"
    )
    is_standalone = standalone_code is not None and doc["code"] == standalone_code
    check(run["mode"] == (directory.name if is_standalone else directory.parent.name), "mode")
    check(run["profile"]["psm"] == (6 if run["mode"] == "ocr" else 3), "segmentation")
    pages = []
    for n, item in enumerate(items, 1):
        p = json.loads((directory / f"{n}.json").read_bytes())
        check(
            p["page"] == n and p["anchor"] == item["address"] and p["geometry"]["object"] == item["value"]["object"],
            "anchor",
        )
        for w in p["words"]:
            for x, y in w["pdf_pt"]:
                check(math.isfinite(x) and math.isfinite(y), "finite")
            # Independent forward check for this unit-scale set.
            g = p["geometry"]
            check(g["rotate"] in (0, 90) and g["unit"] == 1, "control geometry")
            left, b, r, t = g["crop"]
            scale = p["dpi"] / 72
            for (x, y), (u, v) in zip(w["pdf_pt"], w["quad"], strict=True):
                x, y = (x - left) * scale, (t - y) * scale
                width, height = math.ceil((r - left) * scale), math.ceil((t - b) * scale)
                if g["rotate"] == 90:
                    x, y = (t - b) * scale - y, x
                    width, height = height, width
                expected = {0: (x, y), 90: (height - y, x), 180: (width - x, height - y), 270: (y, width - x)}[
                    p["correction_cw"] or 0
                ]
                check(math.dist(expected, (u, v)) <= 1.42, "forward")
        pages.append(p)
    words = [w["text"] for p in pages for w in p["words"]]
    row = {k: run[k] for k in ("code", "pages", "seconds", "cpu_s", "worker_peak_kib", "parent_peak_kib")}
    row.update(
        accepted=True,
        complete=False,
        words=len(words),
        orientation_known=sum(p["correction_cw"] is not None for p in pages),
        disk_bytes=sum(f.stat().st_size for f in directory.glob("*.json")),
        external_calls=0,
        false_confirmations=0,
        targets=["missing"] * len(targets),
    )
    seen = candidates(pages)
    details = dict(
        decimal=sum(bool(DECIMAL.fullmatch(w)) for w in words),
        russian=sum(bool(RUS.fullmatch(w)) for w in words),
        native_glyphs=sum(len(p["native"]["glyphs"]) for p in pages),
        gaps=Counter(gap for p in pages for gap in p.get("gaps", [])),
        rotations=Counter(str(p["correction_cw"]) for p in pages if p["scores"]),
        lexeme_hits=Counter(k for k, s in targets if len(s) >= 3 and s in seen),
    )
    if is_standalone:
        details["angles"] = [p["scores"] for p in pages]
    return row, details, pages


def collect(first, second, standalone, base, rest, *, standalone_code=None):
    index, files = scan(ARCHIVE, True)
    manifest, rows = batch.read_run(first)
    repeat, replay = batch.read_run(second)
    source = {doc["sha"]: doc for doc in documents(index) if doc["format"] == "pdf"}
    check(manifest == repeat and len(rows) == len(source), "PDF set")
    fixtures = json.loads(files["evaluator/estimates/manifest.json"])["fixtures"]
    gold = {f["code"]: f["gold_path"] for f in fixtures}
    details: dict[str, dict[str, dict]] = {}
    groups: dict[str, dict[str, list[dict]]] = {}
    for row, again in zip(rows, replay, strict=True):
        check(
            again == dict(row, seconds=again["seconds"], replay=True)
            and row["state"] == "partial"
            and not row["replay"],
            "replay",
        )
        doc = source.pop(row["sha"])
        code = doc["code"]
        is_standalone = standalone_code is not None and code == standalone_code
        refs = []
        if gold.get(code):
            labels = json.loads(files["evaluator/" + gold[code].removeprefix("resources/corpus/")])
            refs = [
                (k, "".join(str(r[k]).casefold().split()))
                for e in labels["estimates"]
                for r in e["rows"]
                for k in batch.FIELDS
                if r.get(k) not in ("", None)
            ]
        check(list(batch.pages(first, row)) == list(batch.pages(second, again)), "replayed records")
        with (first / row["details"]).open("rb") as stream:
            items = [item for line in stream for item in json.loads(line)["items"]]
        if is_standalone:
            separate, (record,) = batch.read_run(standalone)
            check(
                separate["client"] == manifest["client"]
                and record["sha"] == doc["sha"]
                and list(batch.pages(standalone, record)) == list(batch.pages(first, row)),
                "standalone",
            )
            with (standalone / record["details"]).open("rb") as stream:
                items = [item for line in stream for item in json.loads(line)["items"]]
        entry = details[code] = {}
        original = dict(
            code=code,
            pages=len(items),
            accepted=True,
            complete=False,
            items=len(items),
            d18_pages=row["pages"],
            seconds=row["seconds"],
            external_calls=0,
            false_confirmations=0,
            targets=["missing"] * len(refs),
        )
        modes = ["ocr", "prepared", "paddle"] if is_standalone else ["ocr", "prepared"]
        group = groups.setdefault("standalone" if is_standalone else "rest", {"code": []})
        group["code"].append(original)
        readings = {}
        for mode in modes:
            directory = base / mode if is_standalone else rest / mode / code
            result, entry[mode], readings[mode] = measure(
                directory, doc, refs, items, manifest["client"], standalone_code=standalone_code
            )
            group.setdefault(mode, []).append(result)
        if is_standalone:
            for mode in ("ocr", "prepared"):
                entry[mode]["same_as_paddle_iou50"] = agreement(readings[mode], readings["paddle"])
    check(not source, "missing PDF")
    return details, groups


def main(first, second, standalone, base, rest, out, standalone_code=None):
    details, groups = collect(first, second, standalone, base, rest, standalone_code=standalone_code)
    methods = {}
    for mode in ("ocr", "prepared", "paddle"):
        run_path = base / mode / "run.json"
        if run_path.is_file():
            run = json.loads(run_path.read_bytes())
            methods[mode] = {k: run[k] for k in ("client", "binary", "profile")}
    output = {"observations": details, "methods": methods}
    runs = []
    for group, modes in groups.items():
        reasons = dict(
            gpu="no_gpu", tuned="synthetic_only", codex="no_grant", agy="no_grant", llm="no_profile", vlm="no_profile"
        )
        run = dict(run="pdf_scan_" + group, scope="probe", modes=modes, unavailable=reasons)
        runs.append(run)
        output["pdf-" + group] = run
    report(runs)
    for name, value in output.items():
        (out / (name + ".json")).write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")


if __name__ == "__main__":
    args = sys.argv[1:]
    if len(args) not in (6, 7):
        raise SystemExit("expected FIRST SECOND STANDALONE BASE REST OUT [CODE]")
    first, second, standalone, base, rest, out = map(Path, args[:6])
    main(first, second, standalone, base, rest, out, standalone_code=args[6] if len(args) == 7 else None)
