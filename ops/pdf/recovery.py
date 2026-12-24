"""E05 G1–G4 on real pages. The process holding the transaction exits without unwinding."""

import os
import tempfile
import time
from collections import Counter
from pathlib import Path

from fixtures import book
from layers import bounds, compare, independent, observe, overlap, recognize
from storage import Session, observations, ocr_packets
from tess_profile import ACTIVE
from worker import (
    BINARY,
    ENGINE,
    WORK,
    encode,
    inventory,
    poppler,
    require,
    sha,
)

OCR = {317, *range(482, 489)}


def manifest(profile):
    return {
        "trial": True,
        "production": False,
        "profile": profile,
        "tesseract": ACTIVE.manifest(),
        "binary": BINARY,
        "transport": sha((WORK.parent / "debug/examples/pdf").read_bytes()),
        "frame": sha((ENGINE / "frame.schema.json").read_bytes()),
        "locks": {p.name: sha(p.read_bytes()) for p in ENGINE.glob("*.lock")},
        "coordinator": {
            p.name: sha(p.read_bytes()) for p in Path(__file__).parent.glob("*.py")
        },
        "groups": ["hayro", "poppler", "rten-paddle", "tesseract-lstm"],
    }


def decision(rows, links, header, note, number, control, same_area, image, verified):
    # This fixture has three owners. A repeated header or context is not another target.
    if Counter(rows) != Counter(["row-1", "row-2", "row-3"]):
        return "row_coverage"
    if not image:
        return "no_image"
    if not number or not control:
        return "missing_value"
    if number != control:
        return "decimal_conflict"
    if not same_area:
        return "address_conflict"
    if set(links) != {316, 318, 492} or not note:
        return "footnote_missing"
    if header != "Qty *" or note != "* units x1000":
        return "unit_conflict"
    return "checked_fixture" if verified else "review_required"


def check_table(s, path):
    labels = {n: s.read(f"p{n}-visible")["text"] for n in (316, 317, 318, 492)}
    rows = [
        word
        for n in (316, 317, 318)
        for word in labels[n].split()
        if word.startswith("row-")
    ]
    answers = []
    for layer in ["paddle", "tesseract"]:
        words = [(k, s.read(k)) for k in s.refs if k.startswith("p317-" + layer)]
        # Physical slot first, independent of the recognized number.
        hits = [
            (k, w)
            for k, w in words
            if overlap(bounds(w["quad"]), (330, 260, 428, 330)) > 0.40
        ]
        require(len(hits) == 1, "numeric_address")
        answers.append(hits[0])
    (key, a), (_, b) = answers
    region = bounds(a["quad"])
    control_tr = s.read("p317-ocrtr1")
    require(sha(encode(control_tr)) == b["selector"]["transform"], "control_anchor")
    tr = s.read("p317-ocrtr0")
    require(sha(encode(tr)) == a["selector"]["transform"], "transform_anchor")
    visible = s.image(317, "darkline")
    control = s.image(317, "poppler")
    require(control.tobytes() == poppler(path, 317, 240).tobytes(), "original")
    require(independent(("darkline", "paddle"), ("poppler", "tesseract")), "lineage")
    base = {
        "rows": rows,
        "links": [],
        "header": " ".join(labels[316].split()[2:4]),
        "note": None,
        "number": a["text"],
        "control": b["text"],
        "same_area": overlap(region, bounds(b["quad"])) > 0.5,
        "image": bool(visible.getbbox()),
        "verified": False,
    }
    require(decision(**base) == "footnote_missing", "premature")
    for n in labels:
        if n != 317:
            s.call("link", target=key, context=f"p{n}-visible")
            base["links"].append(n)
    base["note"] = labels[492]
    require(
        a["text"] == b["text"] == "0,8" and decision(**base) == "review_required",
        "unsupported conclusion",
    )
    tests = [
        ("decimal_conflict", {"number": "8"}),
        ("missing_value", {"number": None}),
        ("row_coverage", {"rows": rows[1:]}),
        ("row_coverage", {"rows": rows + rows[:1]}),
        ("footnote_missing", {"note": None}),
        ("footnote_missing", {"links": [316, 318, 491]}),
        ("unit_conflict", {"header": "Kg *"}),
        ("unit_conflict", {"note": "* units x1"}),
        ("address_conflict", {"same_area": False}),
        ("no_image", {"image": False}),
    ]
    for expected, mutation in tests:
        require(decision(**(base | mutation)) == expected, expected)
    # Negative authority tests on the same stored evidence.
    addr = s.refs[key][0]
    wrong = dict(addr, selector=dict(addr["selector"], page=316))
    require(s.call("read", address=wrong) is None, "selector")
    deny = Path(os.environ["PDF_TRIAL"]) / "restricted"
    deny.write_text(key + "\n")
    require(
        s.call("read", address=addr) is None
        and s.read("p492-visible")["text"] == labels[492],
        "scope",
    )
    deny.unlink()
    return {
        "address": s.refs[answers[1][0]][0],
        "control": addr,
        "control_transform": tr,
        "address_transform": control_tr,
        "context": [s.refs[f"p{n}-visible"][0] for n in base["links"]],
        "number": a["text"],
        "note": labels[492],
        "links": base["links"],
        "mutations": [x for x, _ in tests],
        "status": decision(**base),
    }


def recover(path, cut):
    info = inventory(path)
    require(
        info["pages"] == 500 and not info["gaps"] and not info["files"], "inventory"
    )
    plan = [
        {"part": f"p{i}", "page": i, "object": obj, "ocr": i in OCR, "review": i <= 15}
        for i, obj in enumerate(info["objects"], 1)
    ]
    started = time.monotonic()
    stage_calls = Counter()
    # Distinct, versioned low-resolution profiles, same critical raster DPI.
    dpi = 72 if cut == "before" else 90
    s = Session(path, plan, manifest({"dpi": dpi, "ocr_dpi": 240}))

    def read(n, stop=None):
        stage_calls[n, "read"] += 1
        m, a, b = observe(path, n, 240 if n in OCR else dpi)
        require(m["geometry"]["object"] == plan[n - 1]["object"], "page_identity")
        return s.save(
            f"p{n}",
            "read",
            observations(m, a, b),
            "review" if m["gaps"] else None,
            stop,
        )

    def ocr(n, stop=None):
        stage_calls[n, "ocr"] += 1
        m = s.read(f"p{n}-page", True)
        a, b = [s.image(n, k, True) for k in ("darkline", "poppler")]
        o = recognize(m, a, b)
        require(o["paddle"] and o["tesseract"], "empty_ocr")
        return s.save(
            f"p{n}", "ocr", ocr_packets(n, o), "disputed" if o["gaps"] else None, stop
        )

    for n in range(1, 489):
        if n != 317:
            read(n)
        if 482 <= n <= 488:
            s.call("interrupt_ocr", part=f"p{n}")
    prior = s.call("proof")
    reviews = s.call("reviews")
    require(
        len(prior) == 487 and reviews == [f"p{i}" for i in range(1, 16)], "checkpoint"
    )
    if cut == "before":
        read(317, cut)
    else:
        read(317)
        ocr(317, cut)
    checkpoint = s.base
    s.refs.clear()
    s.start()
    require(s.base == checkpoint, "identity")
    s.call("expire")
    pending = s.call("pending")
    remaining = sorted({int(part[1:]) for part, _ in pending})
    require(
        remaining == ([317] if cut == "before" else []) + list(range(482, 501)),
        "reconcile",
    )
    require(s.call("reviews") == reviews, "independent_queue")
    for part, key, sel, h in s.call("anchors"):
        s.refs[key] = (dict(s.base, part=part, ref=key, selector=sel), h)
    require(("p317-page" in s.refs) == (cut == "after"), "commit boundary")
    require(s.call("read", address=s.refs["p316-page"][0]) is None, "premature read")
    print(
        cut,
        "remaining",
        len(remaining),
        "visual",
        len(reviews),
        "stages",
        dict(Counter(stage for _, stage in pending)),
    )
    for part, stage in pending:
        n = int(part[1:])
        fence = read(n) if stage == "read" else ocr(n)
        if 482 <= n <= 488 or n == 317 and stage == "read":
            require(fence == 2, "expired lease")
    require(not s.call("pending"), "incomplete")
    final = s.call("proof")
    require(
        len(final) == 508 and set(map(tuple, prior)) <= set(map(tuple, final)),
        "rewrite",
    )
    require(
        all(stage_calls[i, "read"] == 1 for i in range(1, 501) if i != 317)
        and all(stage_calls[i, "ocr"] == 1 for i in OCR),
        "repeated work",
    )
    stats = s.call("seal")
    require(
        s.read("p6-page")["status"] == "render_blank_confirmed"
        and s.read("p4-page")["geometry"]["rotate"] == 90
        and s.read("p5-page")["paths"] > 0,
        "physical layers",
    )
    for part in reviews:
        n = int(part[1:])
        saved = s.image(n, "poppler")
        control = poppler(path, n, dpi)
        require(control.tobytes() == saved.tobytes(), "visual")
        delta = compare(s.image(n, "darkline"), control)
        proof = sha(encode([part, sha(saved.tobytes()), delta]))
        require(s.call("review", part=part, proof=proof) == 1, "visual duplicate")
    require(
        not s.call("reviews") and s.call("review", part=part, proof=proof) == 0,
        "double review",
    )
    import random

    # Saved seed picks separate routine pages. No additional model dispatches.
    sample = random.Random(500317492).sample(range(16, 316), 15)
    for n in sample:
        require(
            poppler(path, n, dpi).tobytes() == s.image(n, "poppler").tobytes(),
            "sampled render",
        )
    evidence = check_table(s, path)
    print(cut, stats, evidence["number"], evidence["note"], evidence["status"])
    return s, {
        "cut": cut,
        "ms": round(1000 * (time.monotonic() - started)),
        "source": sha(path.read_bytes()),
        "pending": pending,
        "reviews": reviews,
        "storage": stats,
        "table": evidence,
        "stages": len(final),
        "preserved": len(prior),
        "completed_reviews": len(reviews),
        "proofs": sha(encode(final)),
        "spec": sha(encode(s.opening["spec"])),
    }


def exercise():
    p = book()
    old, a = recover(p, "before")
    old.close()
    new, b = recover(p, "after")
    heads = []
    for current, prev in [(new, old), (old, new)]:
        row = new.call("promote", snap=current.base["snap"], previous=prev.base["snap"])
        require(
            row[:2] == [current.base["snap"], sha(encode(current.opening["spec"]))],
            "head",
        )
        heads.append(row)
    require(
        heads[0][2] < heads[1][2] and new.call("read", address=a["table"]["address"]),
        "rollback",
    )
    new.close()
    print("head rollback", heads)
    return {"restarts": [a, b], "heads": heads}


def setup(dir):
    os.environ["PDF_TRIAL"] = str(dir)
    (dir / "originals").mkdir()
    (dir / "denials").write_bytes(b"")


if __name__ == "__main__":
    from worker import probe

    probe()
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        setup(Path(tmp))
        (WORK / "recovery.json").write_bytes(encode(exercise()))
