"""Private offline SCAN-003 replay. No evaluator, labels or training access."""

from collections import Counter
import json
import math
import os
from pathlib import Path
import resource
import subprocess
import sys
import time

from PIL import Image, ImageFilter, ImageOps

from adapters.ocr.grid import continuation, skew
from adapters.ocr.ruled import assign, compare, detect, number, ordered, products, structure
from benchmarks.scan18 import RUS, DECIMAL, agreement
from experiments.scan import Scratch, anchors, clockwise, cpu, prepare, track_workers, worker
from experiments.scan_angles import choose
from geometry import bounds, chain, corners, device, inverse, pt, transform, turn
from worker import encode, require, sha


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=worker.unique)


def mapped(matrix, quad):
    return [pt(matrix, p) for p in quad]


def placement(meta, source):
    hit, = meta["raster"]
    require(hit["info"] == source["info"] and hit["placement"] == source["placement"], "placement")
    tr = transform(meta, 72, None, hit)
    steps = tr["placement"]
    return inverse(chain(*(tuple(map(float, s["forward"])) for s in steps)))


def previous_layers(n, anchor, base, repeat, deskew, historical):
    pages = {}
    for mode in ("prepared", "paddle"):
        pages[mode] = read(base/mode/f"{n}.json")
        earlier = read(repeat/mode/f"{n}.json")
        require(all(pages[mode][k] == earlier[k] for k in
                    ("words", "scores", "geometry", "page", "inverse", "correction_cw", "dpi")),
                "two OCR passes")
    pages["deskew"] = old = read(deskew/f"{n}.json")
    for p in pages.values():
        require(p["page"] == n and p["anchor"] == anchor, "address")
        for w in p["words"]:
            require(len(w["quad"]) == len(w["pdf_pt"]) == 4 and all(
                math.dist(pt(p["inverse"], a), b) < 1e-6
                for a, b in zip(w["quad"], w["pdf_pt"])), "word geometry")
    words = old["words"]
    require(historical["page"] == n and historical["words"] == len(words)
            and historical["deskew_ccw"] == old["deskew_ccw"]
            and historical["unassigned"] == old["unassigned"]
            and historical["decimal"] == sum(bool(DECIMAL.fullmatch(w["text"])) for w in words)
            and historical["russian"] == sum(bool(RUS.fullmatch(w["text"])) for w in words)
            and historical["same_as_paddle_iou50"] == agreement([old], [pages["paddle"]]), "replay")
    return pages


def select(image, cells, budget):
    # Include missing readings, conflicting numbers and multiline descriptions.
    # Rotate through groups so long numeric columns cannot consume all work.
    queues = [[], [], []]
    for i, c in enumerate(cells):
        l, t, r, b = c["box"]
        readings = [m["text"].strip() for m in c["readings"].values() if m["text"].strip()]
        if b-t < 30 or r-l < 30 or (r-l)*(b-t) > 400000:
            continue
        if not readings:
            pixels = image.crop((l+9, t+9, r-9, b-9))
            if sum(pixels.histogram()[:140]) >= 50:
                queues[0].append(i)
        elif len(set(readings)) > 1 or len(readings) < 2:
            numeric = any(number(s) or any(k.isdecimal() for k in s) for s in readings)
            queues[1 if numeric and b-t < 75 else 2].append(i)
    for k in range(budget):
        for q in queues:
            if not budget:
                return
            if k < len(q):
                yield q[k]
                budget -= 1


def local(image, cell, to_pdf, image_from_pdf, mode, words):
    l, t, r, b = cell["box"]
    crop = image.crop((l+6, t+6, r-6, b-6))
    ratio, pad = (1, 12) if mode == "local6" else (2, 20)
    if ratio > 1:
        crop = crop.resize((crop.width*ratio, crop.height*ratio), Image.Resampling.LANCZOS)
        crop = ImageOps.autocontrast(crop)
    view = ImageOps.expand(crop, border=pad, fill=255)
    psm = 7 if mode == "local7" and b-t < 75 else 6
    matrix = (1/ratio, 0, 0, 1/ratio, l+6-pad/ratio, t+6-pad/ratio)
    evidence = dict(psm=psm, dpi=300*ratio, crop_to_deskew=matrix, view_sha=sha(view.tobytes()))
    try:
        results = worker.tesseract(view, 300*ratio, psm=psm)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        return dict(evidence, status=type(exc).__name__)
    hits = []
    for w in results:
        if not w["text"].strip():
            continue
        quad = mapped(matrix, w["quad"])
        x, y, u, v = bounds(quad)
        if not l <= x < u <= r or not t <= y < v <= b:
            return dict(evidence, status="outside")
        w["pdf_pt"] = mapped(to_pdf, quad)
        w["image_px"] = mapped(image_from_pdf, w["pdf_pt"])
        hits.append((len(words)+len(hits), bounds(quad), w["text"]))
    if not hits:
        return dict(evidence, status="empty")
    words.extend(w for w in results if w["text"].strip())
    cell["readings"][mode] = ordered(hits)
    return dict(evidence, status="read")


def analyze(path, n, layers, angle, prior):
    old, page, paddle = [layers[m] for m in ("deskew", "prepared", "paddle")]
    meta, _ = worker.render(path, n, 72)
    require(page["geometry"] == paddle["geometry"] == meta["geometry"] and
            page["correction_cw"] == paddle["correction_cw"] and
            page["dpi"] == paddle["dpi"] == 300, "profiles")
    image_from_pdf = placement(meta, page["images"][0])
    raw = ImageOps.autocontrast(worker.poppler(path, n, 300).convert("L"))
    cw = page["correction_cw"]
    _, to_raw = device(page["geometry"], 300)
    require(cw is not None and math.dist(inverse(chain(to_raw, clockwise(raw.size, cw))),
                                          page["inverse"]) < 1e-6, "rotation")
    img = raw.rotate(-cw, expand=True)
    slant = old["deskew_ccw"]
    require(slant == skew(img), "deskew")
    fixed = img.filter(ImageFilter.MedianFilter(3)).rotate(
        slant, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=255)
    to_pdf = chain(inverse(turn(-slant, img.size, fixed.size)), page["inverse"])
    require(math.dist(old["inverse"], to_pdf) < 1e-6 and page["inverse"] == paddle["inverse"], "transform")
    xs, ys, cells, edges = detect(fixed, prior["x"] if prior else ())
    unused, words = {}, {}
    for mode, source in layers.items():
        words[mode] = source["words"]
        hits = []
        for i, w in enumerate(words[mode]):
            quad = mapped(inverse(to_pdf), w["pdf_pt"])
            w["image_px"] = mapped(image_from_pdf, w["pdf_pt"])
            hits.append((i, bounds(quad), w["text"]))
        unused[mode] = assign(cells, hits, mode)
    for c in cells:
        c["pdf_pt"] = mapped(to_pdf, corners(c["box"]))
        c["image_px"] = mapped(image_from_pdf, c["pdf_pt"])
        c["attempts"] = {}
        compare(c)
    words.update(local6=[], local7=[])
    for i in select(fixed, cells, 24):
        c = cells[i]
        for mode in ("local6", "local7"):
            c["attempts"][mode] = local(fixed, c, to_pdf, image_from_pdf, mode, words[mode])
        compare(c)
    layout = structure(cells, len(xs)-1)
    possible = bool(prior and prior["cells"] and cells and continuation(prior["x"], xs)
                    and layout["column_index_row"] is not None and prior["column_index_row"] is not None)
    return dict(v=1, page=n, anchor=page["anchor"], inverse=to_pdf, image_from_pdf=image_from_pdf,
                image=page["images"][0], x=xs, y=ys, edges=edges, cells=cells, words=words,
                unused=unused, products=products(cells), deskew_ccw=slant, correction_cw=cw,
                independent_cw=angle, previous=prior["anchor"] if possible else None, **layout)


def run(out, export, base, repeat, deskew, independent):
    path = prepare()/"estimates/EST-PDF-SCAN-003.pdf"
    source_sha = sha(path.read_bytes())
    refs, client = anchors(export, path)
    votes = read(independent)
    require(votes["source_sha"] == source_sha and votes["binary"] == worker.BINARY, "vote run")
    worker.ACTIVE.check()
    require(len(refs) == 13, "pages")
    for mode in ("prepared", "paddle"):
        m = read(base/mode/"run.json")
        require(m["sha"] == source_sha and m["pages"] == 13 and m["client"] == client
                and m["mode"] == mode and m["binary"] == worker.BINARY
                and m["profile"] == dict(worker.ACTIVE.manifest(), psm=3), "profile")
    out.mkdir(mode=0o700, parents=True)
    track_workers()
    start, before = time.monotonic(), cpu()
    historical = read(Path("reports/18/tables.json"))["pages"]
    prior, hashes = None, {}
    for n, (item, vote, check) in enumerate(zip(refs, votes["pages"], historical, strict=True), 1):
        counts = Counter()
        for sample in vote["votes"].values():
            counts.update({int(k): value for k, value in sample.items()})
        require(vote["page"] == n and vote["correction_cw"] == choose(counts), "vote page")
        layers = previous_layers(n, item["address"], base, repeat, deskew, check)
        result = analyze(path, n, layers, vote["correction_cw"], prior)
        result.update(source_sha=source_sha)
        raw = encode(result)
        (out/f"{n}.json").write_bytes(raw)
        hashes[str(n)] = sha(raw)
        print(n, len(result["cells"]), len(result["unused"]["deskew"]), flush=True)
        prior = result
    record = dict(v=1, source_sha=source_sha, pages=hashes, profile=worker.ACTIVE.manifest(),
                  binary=worker.BINARY, seconds=round(time.monotonic()-start, 3),
                  cpu_s=round(cpu()-before, 3), worker_peak_kib=max(s["rss_kib"] for s in worker.STATS),
                  parent_peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    (out/"run.json").write_bytes(encode(record))


if __name__ == "__main__":
    os.umask(0o077)
    with Scratch():
        run(*map(Path, sys.argv[1:]))
