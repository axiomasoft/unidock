"""Private per-page observations. No labels, publication or training."""
import json
import math
import os
import resource
import sys
import time
from pathlib import Path

from PIL import ImageOps
from experiments.pdf_placement import prepare, worker
from experiments.mixed_lines import align
from geometry import chain, device, inverse, pt
from ops.scratch import Scratch
from benchmarks import batch
from benchmarks.measure_pdf import track_workers

ANGLES = (0, 90, 180, 270)


def clockwise(size, angle):
    w, h = size
    return {0: (1, 0, 0, 1, 0, 0), 90: (0, 1, -1, 0, h, 0),
            180: (-1, 0, 0, -1, w, h), 270: (0, -1, 1, 0, 0, w)}[angle]


def score(words, horizontal):
    mass = total = 0
    for word in words:
        (x, y), _, (r, b), _ = word["quad"]
        n = sum(c.isalnum() for c in word["text"])
        if n >= 2 and (not horizontal or r-x > b-y):
            mass += n
            total += n * word["confidence"]
    return round(total / mass, 3) if mass >= (30 if horizontal else 6) else 0


def decide(scores):
    first, second = sorted(scores, key=scores.get, reverse=True)[:2]
    if scores[first] >= 75 and scores[first] - scores[second] >= 10:
        return first
    return None


def read(path, page, mode):
    meta, thumb = worker.render(path, page, 72)
    prepared = mode != "ocr"
    # Bound Poppler output even for oversized sheets.
    limit = math.floor(72 * math.sqrt(10_000_000/((thumb.width+1)*(thumb.height+1))))
    dpi = min(300, limit) if prepared else 72
    if not meta["raster"] and meta["native"]["visible"]:
        return dict(page=page, geometry=meta["geometry"], images=[], native=meta["native"],
                    scores={}, correction_cw=None, dpi=72, inverse=None, words=[])
    scores = {}
    if prepared:
        small = worker.poppler(path, page, min(200, dpi)).convert("L")
        w, h = small.size
        sample = small.crop((w//4, h//5, 3*w//4, 4*h//5))
    else:
        sample = thumb
    for angle in ANGLES:
        words = worker.tesseract(sample.rotate(-angle, expand=True), min(200, dpi) if prepared else 72,
                                 psm=3 if prepared else 6)
        scores[angle] = score(words, prepared)
        if not angle:
            base = words
    turn = decide(scores)
    image = ImageOps.autocontrast(worker.poppler(path, page, dpi).convert("L")) if prepared else thumb
    rotated = image.rotate(-(turn or 0), expand=True)
    if mode == "paddle":
        words, _ = worker.paddle(rotated)
    elif prepared or turn:
        words = worker.tesseract(rotated, dpi, psm=3 if prepared else 6)
    else:
        words = base
    g = meta["geometry"]
    _, matrix = device(g, dpi)
    back = inverse(chain(matrix, clockwise(image.size, turn or 0)))
    for word in words:
        word["pdf_pt"] = [pt(back, p) for p in word["quad"]]
        worker.require(all(math.isfinite(v) for p in word["pdf_pt"] for v in p), "coordinate")
    return dict(page=page, geometry=g, images=meta["raster"], native=meta["native"],
                scores=scores, correction_cw=turn, dpi=dpi, inverse=back, words=words)


def cpu():
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return usage.ru_utime + usage.ru_stime + sum(s["cpu_s"] for s in worker.STATS)


def anchors(export, path):
    # Only for the offline corpus. A saved export does not authorize live access.
    sha = worker.sha(path.read_bytes())
    manifest, rows = batch.read_run(export)
    row, = (r for r in rows if r["sha"] == sha)
    worker.require(row["format"] == "pdf" and row["state"] == "partial", "D18")
    records = list(batch.pages(export, row))
    with (export/row["details"]).open("rb") as stream:
        items = [item for line in stream for item in json.loads(line)["items"]]
    for n, ((part, data), item) in enumerate(zip(records, items, strict=True), 1):
        worker.require(part == f"part{n}" and data == item["value"] and data["page"] == n, "anchor")
    return items, manifest["client"]


def run(mode, folder, export, path):
    worker.require(mode in ("ocr", "prepared", "paddle"), "mode")
    items, client = anchors(export, path)
    worker.ACTIVE.check()
    if mode == "paddle":
        worker.probe()
    folder.mkdir(mode=0o700, parents=True)
    worker.STATS.clear()
    start, before = time.monotonic(), cpu()
    info = worker.inventory(path)
    worker.require(info["pages"] == info["poppler"] == len(items), "inventory")
    for n in range(1, info["pages"]+1):
        result = read(path, n, mode)
        item = items[n-1]
        data = item["value"]
        g = result["geometry"]
        worker.require((data["object"], data["rotate"]) == (g["object"], g["rotate"]), "page identity")
        expected = {" ".join(map(str, r["object"])) for r in data["image_resources"]}
        result["gaps"] = list(info["gaps"])
        if expected != {r["placement"]["image"] for r in result["images"]}:
            result["gaps"].append("different_image_sets")
        if result["native"]["hidden"]:
            result["gaps"].append("hidden_layer")
        if result["images"] and result["native"]["visible"]:
            lines = {}
            for word in result["words"]:
                lines.setdefault((word["block"], word["line"]), []).append(word["text"])
            merged = align(result["native"]["visible"], "\n".join(" ".join(v) for v in lines.values()))
            if merged is None:
                result["gaps"].append("layers_unresolved")
            else:
                result["alignment"] = [vars(line) for line in merged]
        result["anchor"] = item["address"]
        (folder/f"{n}.json").write_bytes(worker.encode(result))
        print(mode, n, result["scores"], result["correction_cw"], len(result["words"]), flush=True)
    record = dict(code=path.stem, sha=worker.sha(path.read_bytes()), mode=mode,
                  client=client, binary=worker.BINARY,
                  profile=dict(worker.ACTIVE.manifest(), psm=6 if mode == "ocr" else 3), pages=info["pages"],
                  seconds=round(time.monotonic()-start, 3), cpu_s=round(cpu()-before, 3),
                  worker_peak_kib=max(r["rss_kib"] for r in worker.STATS),
                  parent_peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    (folder/"run.json").write_bytes(worker.encode(record))


if __name__ == "__main__":
    os.umask(0o077)
    with Scratch():
        track_workers()
        root = prepare()
        mode, dest, export = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
        first = root/"estimates/EST-PDF-SCAN-003.pdf"
        if sys.argv[4:] == ["--rest"]:
            for path in sorted([*(root/"common").glob("*.pdf"), *(root/"estimates").glob("*.pdf")]):
                if path != first:
                    run(mode, dest/path.stem, export, path)
        else:
            run(mode, dest, export, first)
