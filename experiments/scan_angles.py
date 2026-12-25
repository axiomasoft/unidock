"""Independent orientation evidence from Darkline/Paddle, without consuming Tesseract results."""

from collections import Counter
import math
import os
from pathlib import Path
import resource
import sys
import time

from benchmarks.ocr.pdf_scan import RUS, DECIMAL
from adapters.ocr.layout.page import ANGLES
from experiments.scan import Scratch, cpu, prepare, track_workers, worker


def evidence(words, applied):
    # Paddle can rotate vertical runs internally. Its first quad edge is
    # directional, so count those runs in the appropriate orientation.
    counts = Counter()
    for word in words:
        text = word["text"]
        if not (RUS.fullmatch(text) or DECIMAL.fullmatch(text)):
            continue
        (x, y), (r, b) = word["quad"][:2]
        if math.hypot(b-y, r-x) < 1:
            continue
        angle = math.degrees(math.atan2(b-y, r-x))
        nearest = round(angle/90)*90
        if abs(angle-nearest) <= 10:
            counts[(applied-nearest) % 360] += len(text)
    return counts


def choose(counts):
    first, second = sorted(ANGLES, key=lambda a: counts.get(a, 0), reverse=True)[:2]
    return first if counts.get(first, 0) >= max(30, 2*counts.get(second, 0)) else None


def inspect(path, n):
    _, image = worker.render(path, n, 200)
    w, h = image.size
    crop = image.crop((w//8, h//8, 7*w//8, 7*h//8))
    # Opposite views test both senses for each of the two axes.
    votes = {}
    counts = Counter()
    for angle in (0, 180):
        words, _ = worker.paddle(crop.rotate(-angle))
        votes[angle] = evidence(words, angle)
        counts.update(votes[angle])
    return dict(page=n, votes=votes, correction_cw=choose(counts))


def run():
    path = prepare()/"estimates/EST-PDF-SCAN-003.pdf"
    track_workers()
    start, before = time.monotonic(), cpu()
    worker.probe()
    order = [3, 4, 1, 2, *range(5, 14)]
    pages = [inspect(path, n) for n in order]
    return dict(v=1, source_sha=worker.sha(path.read_bytes()), binary=worker.BINARY,
                pages=sorted(pages, key=lambda p: p["page"]),
                seconds=round(time.monotonic()-start, 3), cpu_s=round(cpu()-before, 3),
                worker_peak_kib=max(s["rss_kib"] for s in worker.STATS),
                parent_peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


if __name__ == "__main__":
    os.umask(0o077)
    with Scratch():
        raw = worker.encode(run())
        with Path(sys.argv[1]).open("xb") as stream:
            stream.write(raw)
