"""EXP-2 regression. Blind crops for both engines. Labels and scoring stay outside the worker."""

import json
from pathlib import Path

from geometry import address_word, bounds, corners, pt, region_view, transform
from layers import POP, ink, overlap
from worker import STATS, paddle, poppler, render, require, sha, tesseract


def test(inputs):
    cases = json.loads(Path(__file__).with_name("numbers.json").read_text())
    require(
        set(cases) == {p.stem for p in (inputs / "estimates").glob("*.pdf")},
        "EXP-2 roster",
    )
    records = []
    for stem, (angle, truth, expected) in cases.items():
        path = inputs / "estimates" / f"{stem}.pdf"
        m, a = render(path, 1, 144)
        b = poppler(path, 1, 144)
        x, y, r, t = truth
        roi = (x - 8, y - 3, r + 8, t + 3)
        if angle == 270:
            roi = (a.width - roi[3], roi[0], a.width - roi[1], roi[2])
        for engine, im in [("paddle", a), ("tesseract", b)]:
            tr = transform(m, 144, sha(ink(im).tobytes()))
            if engine == "tesseract":
                tr["renderer"] = POP
            view, tr = region_view(im, tr, roi, angle, ratio=4, pad=(20, 20, 20, 20))
            tr["angle_basis"] = "fixed manual slot, clockwise"
            words = paddle(view)[0] if engine == "paddle" else tesseract(view, 576)
            result = " ".join(w["text"] for w in words)
            hit = False
            if words:
                q = bounds([p for w in words for p in w["quad"]])
                token = {"quad": corners(q)}
                try:
                    address_word(tr, token, engine)
                    box = bounds(
                        [
                            pt(tuple(map(float, tr["steps"][0]["forward"])), p)
                            for p in token["pdf_pt"]
                        ]
                    )
                    if angle == 270:
                        box = box[1], a.width - box[2], box[3], a.width - box[0]
                    hit = overlap(box, truth) >= 0.65
                except ValueError:
                    pass
            exact = result == expected
            records.append(
                {
                    "input": stem,
                    "engine": engine,
                    "ms": round(STATS[-1]["us"] / 1000),
                    "peak": STATS[-1]["rss_kib"],
                    "exact": exact,
                    "address": hit,
                    "joint": hit and exact,
                    "miss": not words,
                    "comma": "," in expected and "," in result,
                    "words": words,
                    "transform": tr,
                }
            )
    for k in ["paddle", "tesseract"]:
        print(
            "EXP-2",
            k,
            {
                name: sum(r[name] for r in records if r["engine"] == k)
                for name in ["exact", "address", "joint", "miss", "comma", "ms"]
            },
        )
    return records
