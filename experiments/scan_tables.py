"""Deskew and propose ruled cells on the prepared scan. Keep all unassigned words."""
import json
import os
from pathlib import Path
import sys
import time

from PIL import Image, ImageFilter, ImageOps

from adapters.ocr.layout.geometry import bounds, corners, turn
from benchmarks.ocr.pdf_scan import RUS, DECIMAL, agreement
from experiments.scan import Scratch, cpu, prepare, pt, chain, inverse, track_workers, worker


from adapters.ocr.layout.grid import cells, continuation, grid, skew, rules, projection, boundary  # noqa: F401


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
