"""Deskew and propose ruled cells on the prepared scan. Keep all unassigned words."""
import json
import os
from pathlib import Path
import sys
import time

from PIL import Image, ImageFilter, ImageOps

from experiments.scan import Scratch, cpu, prepare, pt, chain, inverse, track_workers, worker
from geometry import turn, bounds, corners
from benchmarks.scan18 import RUS, DECIMAL, agreement


def projection(image):
    return [255-x for x in image.resize((1, image.height), Image.Resampling.BOX).tobytes()]


def skew(image):
    small = image.copy()
    small.thumbnail((1400, 1400))
    def energy(angle):
        rows = projection(small.rotate(angle, fillcolor=255))
        return sum(x*x for x in rows)
    # Require a meaningful gain over the unchanged page. Never extrapolate.
    baseline = energy(0)
    value, angle = max((energy(k/10), k/10) for k in range(-25, 26))
    return angle if value > 1.08 * baseline and abs(angle) < 2.5 else 0


def rules(profile, minimum=60):
    lines = []
    for pos, value in enumerate(profile):
        if value < minimum:
            continue
        if not lines or pos-lines[-1][-1] > 4:
            lines.append([])
        lines[-1].append(pos)
    return [(line[0]+line[-1])//2 for line in lines if line[-1]-line[0] < 16]


def grid(image):
    return rules(projection(image.transpose(Image.Transpose.TRANSPOSE))), rules(projection(image))


def boundary(image, x, top, bottom):
    if bottom-top < 12:
        return None
    # Ignore intersections. A broken or faint separator remains uncertain.
    strip = image.crop((x-3, top+4, x+4, bottom-4))
    profile = projection(strip)
    ratio = sum(v >= 24 for v in profile)/len(profile)
    return True if ratio >= .7 else False if ratio <= .08 else None


def cells(image, xs, ys):
    if not (4 <= len(xs) <= 64 and 4 <= len(ys) <= 256):
        return
    for row, (top, bottom) in enumerate(zip(ys, ys[1:])):
        start = None
        for col, x in enumerate(xs):
            line = boundary(image, x, top, bottom)
            if line is None:
                start = None
            if line:
                if start is not None:
                    yield row, start, col, (xs[start], top, x, bottom)
                start = col


def continuation(left, right):
    if not 4 <= len(left) == len(right) <= 64:
        return False
    def shape(edges):
        return [(x-edges[0])/(edges[-1]-edges[0]) for x in edges]
    return all(abs(a-b) <= .01 for a, b in zip(shape(left), shape(right)))


def analyze(image, page):
    angle = skew(image)
    clean = image.filter(ImageFilter.MedianFilter(3))
    fixed = clean.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=255)
    back = chain(inverse(turn(-angle, image.size, fixed.size)), page["inverse"])
    words = worker.tesseract(fixed, page["dpi"], psm=3)
    for word in words:
        word["pdf_pt"] = [pt(back, p) for p in word["quad"]]
    xs, ys = grid(fixed)
    table = []
    assigned = set()
    boxes = [bounds(word["quad"]) for word in words]
    for row, first, end, rect in cells(fixed, xs, ys):
        l, t, r, b = rect
        hits = [i for i, (x, y, u, v) in enumerate(boxes) if l <= x < u <= r and t <= y < v <= b]
        worker.require(not assigned.intersection(hits), "overlap")
        assigned.update(hits)
        table.append(dict(row=row, columns=[first,end], words=hits,
                          pdf_pt=[pt(back, p) for p in corners(rect)]))
    return dict(anchor=page["anchor"], page=page["page"], deskew_ccw=angle, inverse=back,
                x=xs, y=ys, cells=table, words=words, unassigned=len(words)-len(assigned))


def run(base, out):
    track_workers()
    path = prepare()/"estimates/EST-PDF-SCAN-003.pdf"
    out.mkdir(mode=0o700, parents=True)
    worker.ACTIVE.check()
    meta = json.loads((base/"prepared/run.json").read_bytes())
    worker.require(meta["sha"] == worker.sha(path.read_bytes()) and meta["pages"] == 13, "source")
    summary, previous = [], None
    start, before = time.monotonic(), cpu()
    for n in range(1, 14):
        page, paddle = [json.loads((base/m/f"{n}.json").read_bytes()) for m in ("prepared","paddle")]
        worker.require(page["page"] == n and page["correction_cw"] is not None, "page")
        img = ImageOps.autocontrast(worker.poppler(path, n, page["dpi"]).convert("L"))
        entry = analyze(img.rotate(-page["correction_cw"], expand=True), page)
        words = [w["text"] for w in entry["words"]]
        possible = bool(previous and previous["cells"] and entry["cells"]
                        and continuation(previous["x"], entry["x"]))
        entry["possible_previous"] = previous["anchor"] if possible else None
        (out/f"{n}.json").write_bytes(worker.encode(entry))
        summary.append(dict(page=n, deskew_ccw=entry["deskew_ccw"], x_rules=len(entry["x"]),
                            y_rules=len(entry["y"]), cells=len(entry["cells"]),
                            spans=sum(c["columns"][1]-c["columns"][0]>1 for c in entry["cells"]),
                            possible_previous=possible, words=len(words), unassigned=entry["unassigned"],
                            decimal=sum(bool(DECIMAL.fullmatch(w)) for w in words),
                            russian=sum(bool(RUS.fullmatch(w)) for w in words),
                            same_as_paddle_iou50=agreement([entry],[paddle])))
        previous = entry
    return dict(pages=summary, seconds=round(time.monotonic()-start,3), cpu_s=round(cpu()-before,3),
                worker_peak_kib=max(s["rss_kib"] for s in worker.STATS))


if __name__ == "__main__":
    os.umask(0o077)
    with Scratch():
        print(json.dumps(run(*map(Path,sys.argv[1:])), indent=2))
