"""E05 acceptance controls. Only local synthetic inputs reach the image simulator."""

import base64
import copy
import io

from fixtures import book, extra, objects, stream, write
from geometry import corners, device, polygon, pt, transform
from layers import independent, ink, observe, recognize
from recovery import manifest
from storage import Session, observations, ocr_packets, record
from worker import (
    WORK,
    dl,
    inventory,
    paddle,
    poppler,
    probe,
    render,
    require,
    run,
    sha,
    unframe,
)


def rejected(func):
    try:
        func()
    except (ValueError, RuntimeError):
        return
    raise AssertionError("unsafe acceptance")


def boot():
    result = probe()
    p = WORK / "mixed.pdf"
    _meta, im = render(p, 1, 300)
    # Force missing model directory, invalid engine override and a partial RGBA body.
    rejected(lambda: paddle(im, models=False))
    rejected(lambda: dl(None, "ocr.ru", 1, 1, "paddle", data=b"1234"))
    rejected(lambda: dl(None, "ocr.ru", 100, 100, data=b"1234"))
    raw = run("page", ["/worker", "page", "1", "72"], p)
    for broken in (
        raw[:3],
        raw[:32],
        raw[:-1],
        raw + b"0",
        raw[:-1] + bytes([raw[-1] ^ 1]),
    ):
        rejected(lambda broken=broken: unframe(broken))
    rejected(lambda: render(p, 9, 72))
    rejected(lambda: render(p, 1, 0))
    require(independent(("darkline", "paddle"), ("poppler", "tesseract")), "control")
    for a, b in [("darkline", "ops"), ("paddle", "paddle"), ("poppler", "poppler")]:
        require(not independent([a], [b]), "dependent")
    print("ru.probe", result, "negative frames 5/5")
    return result


def attachments(path):
    info = inventory(path)
    require(not info["gaps"] and len(info["files"]) == 3, "EF")
    files = info["files"]
    require(
        [base64.b64decode(f["base64"]) for f in files] == [b"one", b"two", b"onlyAF"],
        "AF",
    )
    require(
        [f["sha"] for f in files[:2]] == [f["sha"] for f in info["darkline_files"]],
        "names",
    )
    listed = run("pdfdetach", ["/usr/bin/pdfdetach", "-list", "/input.pdf"], path)
    require(listed.count(b"same.txt") == 2, "pdfdetach")
    nested = inventory(WORK / "nested.pdf")
    require(len(nested["files"]) == 15 and not nested["gaps"], "ObjStm")
    require(sum(f["stream"] == [26, 0] for f in nested["files"]) == 13, "shared")
    require(all(f["spec"] != [29, 0] for f in nested["files"]), "stale")
    require(any("cycle" in g for g in inventory(WORK / "cycle.pdf")["gaps"]), "cycle")
    items = objects(path)
    items[25] = stream(b"/Type /EmbeddedFile", b"PK\x03\x04")
    require(
        inventory(write("archive.pdf", items))["files"][-1]["gap"]
        == "requires_expansion",
        "zip",
    )
    return info


def mixed_case():
    path = WORK / "mixed.pdf"
    info = attachments(path)
    plan = [
        {"part": f"p{i}", "page": i, "object": obj, "ocr": i <= 6}
        for i, obj in enumerate(info["objects"], 1)
    ]
    plan.extend(
        {"part": f"e{i}", "entry": i, "spec": f["spec"], "path": f["path"]}
        for i, f in enumerate(info["files"])
    )
    s = Session(path, plan, manifest({"dpi": 300}))
    numbers = []
    auto = []
    for i in range(1, 9):
        m, a, b = observe(path, i, 300)
        auto.append(m["auto"])
        s.save(f"p{i}", "read", observations(m, a, b), "review" if m["gaps"] else None)
        if i <= 6:
            o = recognize(m, a, b)
            s.save(f"p{i}", "ocr", ocr_packets(i, o), "disputed" if o["gaps"] else None)
            texts = [" ".join(w["text"] for w in o[k]) for k in ("paddle", "tesseract")]
            require(all("0,8" in t and "987,65" in t for t in texts), "critical raster")
            require(
                len(m["raster"]) == 1
                and m["raster"][0]["placement"]["dpi"][0] == (480 if i == 6 else 240),
                "placement",
            )
            numbers.append(
                [
                    sum(x in text for x in ("0,8", "1 234,56", "987,65"))
                    for text in texts
                ]
            )
        if i in (3, 4):
            require(len(m["native"]["visible"].replace(" ", "")) == 16 + i, "19/20")
        if i == 5:
            require(
                "8000" in m["native"]["hidden"]
                and not m["native"]["visible"]
                and all("8000" not in t for t in texts),
                "false layer",
            )
            require(
                b"8000"
                in run(
                    "pdftotext",
                    ["/usr/bin/pdftotext", "-f", "5", "-l", "5", "/input.pdf", "-"],
                    path,
                ),
                "shared text",
            )
        if i == 8:
            require(m["status"] == "render_blank_confirmed", "blank")
    require(auto == [1, 1, 1, 0, 0, 0, 0, 0], "routing")
    for i, f in enumerate(info["files"]):
        part = f"e{i}"
        s.save(part, "read", [record(part, "embedded", {"entry": i}, f)], f["gap"])
    require(not s.call("pending"), "incomplete")
    stats = s.call("seal")
    for i, f in enumerate(info["files"]):
        require(
            sha(base64.b64decode(s.read(f"e{i}-embedded")["base64"])) == f["sha"],
            "EF readback",
        )
    require(
        s.read("p5-trControl")["renderer"] != s.read("p5-tr0")["renderer"],
        "render_identity",
    )
    s.image(5, "poppler")
    s.image(5, "darkline")
    require(
        "8000" in s.read("p5-hidden")["text"] and not s.read("p5-visible")["text"],
        "layer collision",
    )
    require(
        s.read("p1-tr1")["placement"] != s.read("p6-tr1")["placement"], "reused image"
    )
    lo, la, lb = observe(path, 1, 148)
    low = recognize(lo, la, lb)
    require(
        low["paddle"]
        and lo["rgba"] != s.read("p1-page")["rgba"]
        and lo["size"] != s.read("p1-page")["size"]
        and lo["transforms"][0] != s.read("p1-tr0"),
        "DPI reuse",
    )
    s.close()
    print(
        "mixed pages 8 auto",
        auto,
        "numbers",
        numbers,
        "PG",
        stats,
        "Filespec 3/3 nested 15/15",
    )
    return {
        "auto": auto,
        "numbers": numbers,
        "stats": stats,
        "files": [{k: v for k, v in f.items() if k != "base64"} for f in info["files"]],
    }


def tables():
    expected = [
        ["Item", "Quantity", "Price"],
        ["Test A", "0,8", "1 234,56"],
        ["Test B", "3", "125,00"],
        ["Test C", "7", "42,00"],
    ]
    reports = []
    for file, index, method in [
        ("mixed.pdf", 0, "Lattice"),
        ("mixed.pdf", 1, "Stream"),
        ("hybrid.pdf", 0, "Hybrid"),
    ]:
        p = WORK / file
        output = dl(p, "tables", 7)[0][index]
        require(method in output["methods"] and not output["failed"], "method")
        cells = [
            [c.strip() for c in line.split("|")[1:-1]]
            for line in output["markdown"].splitlines()
            if "---" not in line
        ]
        m, _ = render(p, 7, 72)
        manual = [[""] * 3 for _ in range(4)]
        for text, _, q, h, c in m["native"]["glyphs"]:
            if not (h or c):
                x, y = q[0]
                manual[int((y - 60) // 30)][int(x >= 130) + int(x >= 220)] += text
        require(cells == manual == expected, "cell coverage")
        reports.append(method)
    print("tables", reports, "12/12 each")
    return reports


def geometry():
    for rect in [(1, 0, 0, 2), (0, 0, 0, 1), (0, 0, 1, float("nan"))]:
        rejected(lambda rect=rect: corners(rect))
    for poly in [
        [(0, 0), (2, 2), (2, 0), (0, 2)],
        [(1, 0), (2, 0), (3, 0), (4, 0)],
        corners((-1, 0, 2, 2)),
    ]:
        rejected(lambda poly=poly: polygon(poly, (4, 4)))
    m, a, b = observe(WORK / "form1.pdf", 1, 72)
    require(
        len(m["transforms"]) == 3 and "overlap" in m["gaps"] and m["paths"] > 0,
        "overlap or ink",
    )
    require(
        "vector_review" in m["gaps"]
        and "ink_without_native" in m["gaps"]
        and ink(a).crop((4, 174, 11, 217)).getbbox(),
        "freehand addition",
    )
    require(any(q["op"] == "Form" for q in m["transforms"][1]["placement"]), "form")
    forged = copy.deepcopy(m)
    forged["operators"][0]["path"][0]["matrix"][4] += 50
    rejected(lambda: transform(forged, 72, None, forged["raster"][0]))
    m, a, b = observe(WORK / "form.pdf", 1, 72)
    require("geometry" in m["gaps"] and m["geometry"]["unit"] == 2, "unscaled UserUnit")
    rejected(lambda: observations(m, a, b))
    # Both pinned renderers ignore UserUnit. Repeat with explicit scale; leave the raw path disabled.
    m, a = render(WORK / "form.pdf", 1, 144)
    b = poppler(WORK / "form.pdf", 1, 144)
    require(a.size == b.size == (680, 440), "unit")
    tr = transform(m, 72, sha(ink(a).tobytes()), m["raster"][0])
    require(
        tr["user_unit"] == 2000000
        and tr["crop"] == [10000000, 10000000, 350000000, 230000000],
        "unit",
    )
    require(a.convert("L").crop((20, 188, 216, 380)).getextrema()[0] < 10, "ink")
    geo = {"unit": 2, "crop": [40, 50, -2, 7], "rotate": 0, "media": [0, 0, 30, 40]}
    crop, mat = device(geo, 72)
    require(crop == (0, 7, 30, 40) and pt(mat, (60, 14)) == (60, 66), "intersect")
    return tr


def simulator():
    # Real byte transfer to an isolated local consumer, with an explicit one-region grant.
    path = WORK / "mixed.pdf"
    _m, im = render(path, 5, 300)
    region = (390, 310, 540, 415)
    sent = set()

    def send(box):
        require(box == region and box not in sent, "outside grant or duplicate")
        tile = im.crop(box)
        stream = io.BytesIO()
        tile.save(stream, format="PNG")
        data = stream.getvalue()
        received = run(
            "image-simulator",
            [
                "/usr/bin/python3",
                "-IB",
                "-c",
                (
                    "import io,sys,hashlib;from PIL import Image;x=Image.open(io.BytesIO(sys.stdin.buffer.read()));"
                    "print(hashlib.sha256(x.tobytes()).hexdigest())"
                ),
            ],
            data=data,
        )
        require(received.decode().strip() == sha(tile.tobytes()), "no_image")
        sent.add(box)

    rejected(lambda: send((0, 0, *im.size)))
    send(region)
    rejected(lambda: send(region))
    require(len(sent) == 1, "simulator")
    return {"sent": len(sent), "region": region}


def mutations(inputs):
    rejected(lambda: inventory(inputs / "samples/EST-PDF-MINIMAL-001.pdf"))
    changed = book(unit="x1")
    missing = book(image=False)
    require(
        "x1" in render(changed, 492, 72)[0]["native"]["visible"]
        and not render(missing, 317, 72)[0]["raster"],
        "revision",
    )
    require(
        len({sha(p.read_bytes()) for p in (changed, missing, book())}) == 3, "version"
    )
    items = objects(WORK / "mixed.pdf")
    items[0] = items[0].replace(b"/AF [25", b"/AF [999")
    require(inventory(write("missing.pdf", items))["gaps"], "unresolved AF")
    shifted = WORK / "shifted.pdf"
    shifted.write_bytes(b"prefix\n" + (WORK / "mixed.pdf").read_bytes())
    # A repaired or suspicious prefix never gets an unqualified complete inventory.
    rejected(lambda: inventory(shifted))
    return {"changed": True, "missing": True, "broken": True}


def check(inputs):
    extra()
    return {
        "boot": boot(),
        "mixed": mixed_case(),
        "tables": tables(),
        "transform": geometry(),
        "simulator": simulator(),
        "mutations": mutations(inputs),
    }
