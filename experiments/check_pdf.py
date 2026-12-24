"""Reconcile E05 evidence offline. No import of the candidate, no inference or database."""

import argparse
import copy
import csv
import json
from collections import Counter
from pathlib import Path

from jsonschema import Draft202012Validator

from benchmarks import corpus
from benchmarks.corpus import ROOT, check, sha


def read(path):
    return json.loads(path.read_bytes())


def digest(data):
    return sha(
        json.dumps(
            data,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    )


def schema(name):
    return Draft202012Validator(read(ROOT / "schemas/v1" / f"{name}.json"))


def restarts(e):
    address = schema("address")
    transform = schema("transform")
    before, after = e["restarts"]
    check(
        before["source"] == after["source"] and before["spec"] != after["spec"],
        "versions",
    )
    head, rollback = e["heads"]
    check(head[2] < rollback[2], "generation")
    for result, cut, active in ((before, "before", rollback), (after, "after", head)):
        check(
            result["cut"] == cut
            and result["stages"] == 508
            and result["preserved"] == 487,
            "stage proofs",
        )
        expected = [(f"p{i}", "read") for i in range(489, 501)] + [
            (f"p{i}", "ocr") for i in range(482, 489)
        ]
        if cut == "before":
            expected.extend([("p317", "read"), ("p317", "ocr")])
        check(sorted(map(tuple, result["pending"])) == sorted(expected), "remaining")
        check(
            result["reviews"] == [f"p{i}" for i in range(1, 16)]
            and result["completed_reviews"] == 15,
            "reviews",
        )
        table = result["table"]
        check(
            table["status"] == "review_required"
            and table["number"] == "0,8"
            and table["note"] == "* units x1000",
            "value",
        )
        check(
            table["links"]
            == [316, 318, 492]
            == [x["selector"]["page"] for x in table["context"]],
            "context",
        )
        check(active[:2] == [table["address"]["snap"], result["spec"]], "rollback")
        for a in [table["address"], table["control"], *table["context"]]:
            address.validate(a)
            check(
                a["snap"] == active[0] and a["part"] == f"p{a['selector']['page']}",
                "anchor",
            )
        for field, layer in (("address", "tesseract"), ("control", "paddle")):
            sel = table[field]["selector"]
            tr = table[field + "_transform"]
            transform.validate(tr)
            check(
                sel["transform"] == digest(tr)
                and sel["layer"] == layer
                and sel["page"] == tr["page"] == 317,
                "transform",
            )
            # The fixture specifies a fixed numeric box in the 240-DPI page.
            poly = sel["polygon"]
            xs = [v["x"] / 1e6 for v in poly]
            ys = [v["y"] / 1e6 for v in poly]
            check(
                tr["dpi"] == 240
                and len(poly) == 4
                and 330 <= min(xs) < 350
                and 410 < max(xs) <= 428
                and 260 <= min(ys) < 275
                and 310 < max(ys) <= 330,
                "numeric region",
            )
        check(
            table["address_transform"]["renderer"]
            != table["control_transform"]["renderer"],
            "dependent control",
        )


def challenge(evidence):
    # Recompute the checks on deliberately damaged in-memory copies.
    for expected in (
        "remaining",
        "anchor",
        "numeric region",
        "transform",
        "value",
        "reviews",
    ):
        damaged = copy.deepcopy(evidence)
        result = damaged["restarts"][0]
        table = result["table"]
        if expected == "remaining":
            result["pending"].pop()
        elif expected == "anchor":
            table["address"]["selector"]["page"] = 316
        elif expected == "numeric region":
            table["address"]["selector"]["polygon"][0]["x"] = 0
        elif expected == "transform":
            table["address_transform"]["dpi"] = 144
        elif expected == "value":
            table["note"] = "* units x1"
        else:
            result["completed_reviews"] -= 1
        try:
            restarts(damaged)
        except ValueError as error:
            check(str(error) == expected, "wrong rejection")
        else:
            raise ValueError(f"false acceptance of {expected}")


def private_scores(folder, evidence):
    """Score the fixed EXP-2 crops in their upright frame without engine transforms."""
    labels = read(ROOT / "experiments/pdf/numbers.json")
    rows = read(folder / "slots.json")
    expected = Counter(
        (code, engine) for code in labels for engine in ("paddle", "tesseract")
    )
    check(
        Counter((r["input"], r["engine"]) for r in rows) == expected, "slot inventory"
    )
    for row in rows:
        _, (left, top, right, bottom), text = labels[row["input"]]
        words = row["words"]
        exact = " ".join(w["text"] for w in words) == text
        hit = False
        if words:
            # 20 px of padding around a fourfold enlargement. The ROI
            # extends 8 px horizontally and 3 px vertically beyond the label.
            xs, ys = zip(*(point for w in words for point in w["quad"]))
            x0, x1 = [(x - 20) / 4 - 8 for x in (min(xs), max(xs))]
            y0, y1 = [(y - 20) / 4 - 3 for y in (min(ys), max(ys))]
            width, height = right - left, bottom - top
            shared = max(0, min(width, x1) - max(0, x0)) * max(
                0, min(height, y1) - max(0, y0)
            )
            area = width * height + (x1 - x0) * (y1 - y0) - shared
            hit = shared >= 0.65 * area
        check(
            row["exact"] == exact
            and row["address"] == hit
            and row["joint"] == (hit and exact)
            and row["miss"] == (not words)
            and row["comma"] == ("," in text and any("," in w["text"] for w in words)),
            "slot score",
        )
    for engine, totals in evidence["slots"].items():
        for key, count in totals.items():
            check(
                sum(r[key] for r in rows if r["engine"] == engine) == count,
                "slot total",
            )
    times = read(folder / "worker-times.json")
    check(set(evidence["performance"]) == {r["op"] for r in times}, "operation roster")
    for op, stats in evidence["performance"].items():
        runs = [r for r in times if r["op"] == op]
        check(
            stats
            == {
                "calls": len(runs),
                "ms": sum(r["us"] for r in runs) // 1000,
                "peak_kib": max(r["rss_kib"] for r in runs),
                "failed": sum(r["exit"] != 0 for r in runs),
            },
            "performance",
        )


def private_pages(folder, row):
    from PIL import Image

    refs = read(folder / "refs.json")
    check(len(refs) == int(row["blocks"]), "block count")
    ids = set()
    for key, (addr, _) in refs.items():
        ids.add((addr["space"], addr["rev"], addr["snap"]))
        check(
            addr["ref"] == key and addr["part"] == f"p{addr['selector']['page']}",
            "address",
        )
    check(len(ids) == 1, "snapshot")
    totals = Counter()
    for n in range(1, int(row["pages"]) + 1):
        m = read(folder / f"{n}.json")
        o = read(folder / f"{n}.ocr.json")
        check(m["page"] == n and o["source"] == [m["rgba"], m["control"]], "ocr source")
        totals.update(
            glyphs=len(m["native"]["glyphs"]),
            placements=len(m["raster"]),
            vectors=m["paths"],
            annotations=len(m["annotations"]),
            diff=len(m["differences"]),
            paddle=len(o["paddle"]),
            tess=len(o["tesseract"]),
            agreement=sum(c["reason"] == "agreement" for c in o["checks"]),
            gaps=int(bool(m["gaps"] or o["gaps"])),
            blank=int(m["status"] == "render_blank_confirmed"),
        )
        w, h = m["size"]
        for file, layer, mode, field in [
            ("a", "darkline", "RGBA", "rgba"),
            ("b", "poppler", "RGB", "control"),
        ]:
            pixels = Image.new(mode, (w, h))
            i = 0
            for y in range(0, h, 256):
                for x in range(0, w, 256):
                    path = folder / f"{n}-{file}-{x}-{y}.png"
                    addr, expected = refs[f"p{n}-{layer}{i}"]
                    check(
                        sha(path.read_bytes()) == expected
                        and addr["selector"]["layer"] == layer,
                        "tile hash",
                    )
                    with Image.open(path) as tile:
                        check(
                            tile.size == (min(w - x, 256), min(h - y, 256)), "tile size"
                        )
                        pixels.paste(tile, (x, y))
                    i += 1
            totals["png"] += i
            check(sha(pixels.tobytes()) == m[field], "pixel hash")
    check(
        all(int(row[key]) == count for key, count in totals.items()), "private counts"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "run", type=Path, nargs="?", help="optional private corpus/runs/e05-* directory"
    )
    folder = parser.parse_args().run
    corpus.prepare()
    published = ROOT / "reports/05"
    evidence = read(folder / "acceptance.json" if folder else published / "pdf-e05.json")
    report = folder / "report.csv" if folder else published / "pdf.csv"
    check(
        sha(report.read_bytes()) == evidence["report_sha"]
        and evidence["corpus"] == corpus.VERSION,
        "report",
    )
    check(
        not evidence["ops"]["production"]
        and not evidence["ops"]["automatic_confirmation"],
        "admission",
    )
    check(
        evidence["geometry"]["poppler"]["joint"] == 30
        and evidence["geometry"]["poppler"]["over1"] == 0,
        "geometry",
    )
    check(
        evidence["simulator"]["sent"] == 1 and len(evidence["mixed"]["files"]) == 3,
        "control",
    )
    check(
        sha((ROOT / "experiments/pdf/numbers.json").read_bytes()) == evidence["labels_sha"],
        "EXP-2",
    )
    restarts(evidence)
    challenge(evidence)
    if folder:
        private_scores(folder, evidence)
    with report.open(newline="") as src:
        rows = list(csv.DictReader(src))
    roster = {
        r["code"]: r["sha"]
        for r in corpus.documents(read(corpus.ARCHIVE / "index.json"))
        if r["format"] in ("pdf", "jpg", "png")
    }
    check(
        len(rows) == len(roster) == 14
        and {r["input"]: r["sha"] for r in rows} == roster,
        "roster",
    )
    for key, value in evidence["regression"].items():
        check(sum(int(r[key]) for r in rows) == value, key)
    check(evidence["regression"]["pages"] == 35, "pages")
    for row in rows:
        check(
            0 < int(row["pages"]) == int(row["render"]) and int(row["max"]) <= 1048576,
            "coverage",
        )
        if folder:
            private_pages(folder / row["input"], row)
    print(
        "E05 reconciled",
        len(rows),
        "inputs,",
        evidence["regression"]["pages"],
        "pages, 2 restarts",
        "with pixel hashes" if folder else "(public counters)",
    )


if __name__ == "__main__":
    main()
