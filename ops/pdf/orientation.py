"""Reproduce the 15 P03.2 controls. Ground truth comes from glyph ink before placement."""

import importlib.util
import json
import math
import zlib

from fixtures import stream, write
from geometry import (
    address_word,
    bounds,
    chain,
    corners,
    device,
    pt,
    region_view,
)
from layers import POP, ink, observe, overlap
from worker import ROOT, WORK, encode, require, sha, tesseract

LAB = ROOT / "plan/lab/reviews/P03.2/round-01"
spec = importlib.util.spec_from_file_location("reference", LAB / "orientation.py")
ref = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ref)


def build(case):
    ops = []
    images = []
    for i, angle in enumerate(case["pixelsCW"]):
        im, _ = ref.tile(i, angle, case["skew"])
        x, y, n = ref.slots[i]
        images.append(
            stream(
                b"/Type /XObject /Subtype /Image /Width 400 /Height 400 /ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /FlateDecode",
                zlib.compress(im.tobytes()),
            )
        )
        m = {
            0: (n, 0, 0, n, x, y),
            90: (0, -n, n, 0, x, y + n),
            180: (-n, 0, 0, -n, x + n, y + n),
            270: (0, n, -n, 0, x + n, y),
        }[case["ctm"]]
        ops.append("q " + " ".join(map(str, m)) + f" cm /I{i} Do Q")
    if case["falseNative"]:
        ops.append("BT /F 26 Tf 3 Tr 45 196 Td (999999) Tj ET")
    page = f"""<< /Type /Page /Parent 2 0 R /MediaBox [0 0 480 338] /CropBox [11 17 454 310] /Rotate {case["rotate"]}
    /Resources << /XObject << /I0 6 0 R /I1 7 0 R >> /Font << /F 4 0 R >> >> /Contents 5 0 R >>"""
    return write(
        "angle-" + case["case"] + ".pdf",
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            page.encode(),
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            stream(b"", "\n".join(ops).encode()),
            *images,
        ],
    )


def mask_delta(im, box):
    l, t, r, b = box
    x, y = math.floor(l) - 10, math.floor(t) - 10
    outer = im.convert("L").crop((x, y, math.ceil(r) + 10, math.ceil(b) + 10))
    a, c, d, e = outer.point(lambda p: 255 if p < 128 else 0).getbbox()
    return max(abs(u - v) for u, v in zip(box, [a + x, c + y, d + x, e + y]))


def select(votes):
    best = max(votes)
    return votes.index(best) * 90 if best > 0 and votes.count(best) == 1 else None


def controls():
    cases = [
        json.loads(line)
        for line in (LAB / "orientation.jsonl").read_text().splitlines()
        if '"case"' in line
    ]
    rows = []
    for case in cases:
        m, a, b = observe(build(case), 1, 173)
        require(len(m["transforms"]) == 3, "placement")
        require(bool(m["native"]["hidden"]) == case["falseNative"], "hidden")
        _, dev = device(m["geometry"], 173)
        for i, tr in enumerate(m["transforms"][1:]):
            truth = bounds([pt(dev, p) for p in corners(case["ink"][i])])
            full = chain(
                *[list(map(float, x["forward"])) for x in tr["placement"]], dev
            )
            region = bounds([pt(full, p) for p in corners((0, 0, 400, 400))])
            tr = dict(tr, renderer=POP, ink_check=sha(ink(b).tobytes()))
            runs = []
            for angle in range(0, 360, 90):
                crop, tr2 = region_view(
                    b, tr, region, angle, case["skew"], 0.87, (13, 9, 17, 11)
                )
                words = tesseract(crop, 173, "eng")
                score = sum(w["text"] == "TOTAL" for w in words)
                runs.append((score, words, tr2))
            votes = [r[0] for r in runs]
            angle = select(votes)
            require(angle is not None, "ambiguous")
            _, words, tr2 = runs[angle // 90]
            nums = [w for w in words if w["text"].isdigit()]
            require(len(nums) == 1, "digit")
            w = nums[0]
            address_word(tr2, w, "tesseract")
            box = bounds([pt(dev, p) for p in w["pdf_pt"]])
            joint = overlap(box, truth) >= 0.65 and w["text"] == ref.digits[i]
            require(
                overlap(
                    (box[0], box[1] + 55 * 173 / 72, box[2], box[3] + 55 * 173 / 72),
                    truth,
                )
                < 0.65,
                "negative shift",
            )
            inv = chain(
                *[list(map(float, s["inverse"])) for s in reversed(tr2["steps"])]
            )
            fwd = chain(*[list(map(float, s["forward"])) for s in tr2["steps"]])
            require(
                max(math.dist(p, pt(inv, pt(fwd, p))) for p in corners(case["ink"][i]))
                < 1e-6,
                "inverse",
            )
            rows.append(
                {
                    "case": case["case"],
                    "slot": i,
                    "votes": votes,
                    "angle": angle,
                    "joint": joint,
                    "transform": tr2,
                    "poppler": mask_delta(b, truth),
                    "darkline": mask_delta(a, truth),
                    "address": w["selector"],
                }
            )
    print(
        "ink",
        len(rows),
        "joint",
        sum(r["joint"] for r in rows),
        {
            k: (sum(r[k] > 1 for r in rows), max(r[k] for r in rows))
            for k in ["poppler", "darkline"]
        },
    )
    require(
        len(rows) == 30 and all(r["poppler"] <= 1 and r["joint"] for r in rows),
        "ink or address",
    )
    require(select([1, 1, 0, 0]) is None and select([0] * 4) is None, "tie")
    return rows


if __name__ == "__main__":
    (WORK / "angles.json").write_bytes(encode(controls()))
