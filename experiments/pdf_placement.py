"""Diagnostic only. Compare page rotation, embedded image geometry and OCR orientation."""
from collections import Counter
import json
import math
from pathlib import Path
import sys

from benchmarks.corpus import ROOT, check, prepare
from ops.scratch import Scratch

sys.path.insert(0, str(ROOT/"experiments/pdf"))
import worker


def direction(quad):
    (x, y), (u, v) = quad[:2]
    if math.hypot(u-x, v-y) < 1e-6:
        return "degenerate"
    angle = math.degrees(math.atan2(v-y, u-x))
    nearest = round(angle/90)*90
    return str(nearest % 360) if abs(angle-nearest) <= 1 else "oblique"


def vote(image):
    # Reproduce the weighting of PdfScanRotation on bounded previews.
    # The renderer, segmentation mode and language profile can differ.
    image.thumbnail((1100, 1100))
    scores = []
    for angle in (0, 90, 180, 270):
        weight = total = 0
        for word in worker.tesseract(image.rotate(-angle, expand=True), 72):
            n = sum(c.isalnum() for c in word["text"])
            if n >= 2:
                total += n * word["confidence"]
                weight += n
        scores.append((total / weight if weight >= 6 else 0, angle))
    (top, angle), (second, _) = sorted(scores, reverse=True)[:2]
    return str(angle) if top >= 75 and top-second >= 10 else "unknown"


def controls():
    # Import after selecting the private workspace so fixtures never change target/e05.
    from orientation import LAB, build
    expected = {"base": (0, 0), "placement90": (0, 90), "rotate90": (90, 90), "inside90": (0, 0)}
    result = {}
    for line in (LAB/"orientation.jsonl").read_text().splitlines():
        case = json.loads(line)
        name = case.get("case")
        if name not in expected:
            continue
        meta, _ = worker.render(build(case), 1, 72)
        rotation, edge = expected[name]
        edges = [direction(hit["placement"]["quad"]) for hit in meta["raster"]]
        check(meta["geometry"]["rotate"] == rotation and edges == [str(edge)]*2, "geometry control")
        result[name] = dict(page_rotation=rotation, image_edge=edges, pixels_cw=case["pixelsCW"])
    check(result.keys() == expected.keys(), "missing control")
    return result


def run(root):
    worker.ACTIVE.check()
    synthetic = controls()
    counts = {}
    for path in sorted((root/"estimates").glob("*.pdf")):
        info = worker.inventory(path)
        check(info["pages"] == info["poppler"], "page count")
        pages, images, votes = Counter(), Counter(), Counter()
        for number in range(1, info["pages"]+1):
            meta, image = worker.render(path, number, 72)
            pages[str(meta["geometry"]["rotate"])] += 1
            images.update(direction(hit["placement"]["quad"]) for hit in meta["raster"])
            if path.stem == "EST-PDF-SCAN-003":
                votes[vote(image)] += 1
        counts[path.stem] = dict(page_rotation=pages, image_edge=images, suggested_clockwise=votes,
                                 inventory_gaps=len(info["gaps"]))
    check(len(counts) == 10 and sum(sum(r["page_rotation"].values()) for r in counts.values()) == 28,
          "incomplete sample")
    return dict(binary=worker.BINARY, profile=worker.ACTIVE.name, dpi=72, controls=synthetic, files=counts)


if __name__ == "__main__":
    with Scratch() as tmp:
        # Only inspect/render and Tesseract use this workspace. Paddle is not invoked.
        worker.WORK = Path(tmp)
        print(json.dumps(run(prepare()), sort_keys=True, indent=2))
