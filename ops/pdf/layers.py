"""Observations and regional challenges. Agreement never implies D15 clearance."""

import copy
import io
from pathlib import Path
from subprocess import TimeoutExpired

from geometry import address_word, bounds, pt, region_view, transform
from PIL import Image, ImageChops, ImageDraw
from worker import (
    BINARY,
    LIMIT,
    paddle,
    poppler,
    render,
    require,
    run,
    sha,
    tesseract,
)

POP = sha(Path("/usr/bin/pdftoppm").read_bytes())
GROUPS = {
    "darkline": "hayro",
    "ops": "hayro",
    "poppler": "poppler",
    "paddle": "rten-paddle",
    "tesseract": "tesseract-lstm",
}


def independent(left, right):
    # Compare vulnerable stages, before any normalization or joining.
    return len(left) == len(right) > 0 and all(
        GROUPS[a] != GROUPS[b] for a, b in zip(left, right)
    )


def rects(size, stride=256):
    w, h = size
    for y in range(0, h, stride):
        for x in range(0, w, stride):
            yield x, y, min(x + stride, w), min(y + stride, h)


def tiles(im):
    for rect in rects(im.size):
        out = io.BytesIO()
        tile = im.crop(rect)
        tile.save(out, format="PNG")
        data = out.getvalue()
        require(
            len(data) <= 1048576
            and Image.open(io.BytesIO(data)).tobytes() == tile.tobytes(),
            "tile",
        )
        yield rect, data


def ink(im):
    # Keep even a faint stroke. Never use an OCR threshold as proof of blankness.
    return ImageChops.invert(im.convert("RGB")).convert("L")


def compare(a, b):
    if a.size != b.size:
        return [
            {"reason": "buffer_mismatch", "size": list(a.size), "control": list(b.size)}
        ]
    diff = ImageChops.difference(a.convert("RGB"), b.convert("RGB"))
    regions = []
    for rect in rects(a.size):
        crop = diff.crop(rect)
        box = crop.getbbox()
        if box:
            x, y = rect[:2]
            regions.append(
                {
                    "box": [x + box[0], y + box[1], x + box[2], y + box[3]],
                    "peak": max(t[1] for t in crop.getextrema()),
                    "reason": "render_difference",
                }
            )
    return regions


def overlap(a, b):
    x, y, r, t = a
    u, v, s, z = b
    shared = max(0, min(r, s) - max(x, u)) * max(0, min(t, z) - max(y, v))
    return shared / max(1, (r - x) * (t - y) + (s - u) * (z - v) - shared)


def picture(path):
    raw = run(
        "image",
        [
            "/usr/bin/python3",
            "-IB",
            "-c",
            (
                'import sys,struct;from PIL import Image;im=Image.open("/input.pdf",formats=["JPEG","PNG"]);'
                'assert im.width*im.height<=16777216;sys.stdout.buffer.write(struct.pack(">II",*im.size)+im.convert("RGBA").tobytes())'
            ),
        ],
        path,
    )
    w, h = int.from_bytes(raw[:4], "big"), int.from_bytes(raw[4:8], "big")
    require(0 < w * h <= LIMIT and len(raw) == 8 + w * h * 4, "pixels")
    m = {
        "page": 1,
        "geometry": {
            "media": [0, 0, w, h],
            "crop": [0, 0, w, h],
            "unit": 1,
            "rotate": 0,
        },
        "device": [1, 0, 0, 1, 0, 0],
        "size": [w, h],
        "raster": [],
        "operators": [],
        "drawn": 0,
        "paths": 0,
        "annotations": [],
        "native": {"visible": "", "hidden": "", "glyphs": [], "fonts": []},
        "auto": None,
    }
    return m, Image.frombytes("RGBA", (w, h), raw[8:])


def observe(path, n, dpi):
    pdf = path.suffix == ".pdf"
    if pdf:
        m, a = render(path, n, dpi)
        b = poppler(path, n, dpi)
    else:
        require(dpi == 72 and n == 1, "image_space")
        m, a = picture(path)
        b = a.copy()
    gaps = []
    diff = compare(a, b)
    if diff:
        gaps.append("render_difference")
    if not pdf:
        gaps.append("shared_decode")
    if m["operators"] is None:
        gaps.append("operators")
    images = m["raster"]
    if m["drawn"] != len(images) or len(images) != sum(
        op["op"] == "Image" for op in m["operators"] or []
    ):
        gaps.append("placement_count")
    mask = ink(a)
    for hit in images:
        if hit["clipped"] or hit["info"].get("masked"):
            gaps.append("clip_or_mask")
        if any(
            overlap(other["visible"], hit["visible"]) > 0
            for other in images
            if other is not hit
        ):
            gaps.append("overlap")
    tr = []
    for hit in [None, *images]:
        try:
            tr.append(
                transform(
                    m,
                    dpi,
                    sha(mask.tobytes()),
                    hit,
                    BINARY if pdf else sha(b"Pillow RGBA"),
                )
            )
        except (ValueError, TypeError, IndexError):
            gaps.append("geometry" if hit is None else "placement")
    if m["native"]["hidden"]:
        gaps.append("hidden_layer")
    if m["annotations"]:
        gaps.append("annotation_review")
    if m["paths"]:
        gaps.append("vector_review")
    blank = a.convert("RGB").getextrema() == ((255, 255),) * 3
    if blank and (diff or gaps or images or m["native"]["glyphs"] or m["operators"]):
        gaps.append("unexplained_blank")
    outside = mask.copy()
    draw = ImageDraw.Draw(outside)
    for text, _, quad, hidden, covered in m["native"]["glyphs"]:
        if not (hidden or covered or text.isspace()):
            poly = [pt(m["device"], p) for p in quad]
            draw.polygon(poly, fill=0)
            if not mask.crop(bounds(poly)).getbbox():
                gaps.append("unpainted_text")
    unlabelled = [r for r in rects(a.size) if outside.crop(r).getbbox()]
    if unlabelled:
        gaps.append("ink_without_native")
    m.update(
        status="render_blank_confirmed" if blank and not gaps else "not_reviewed",
        transforms=tr,
        differences=diff,
        gaps=sorted(set(gaps)),
        unlabelled=unlabelled,
        rgba=sha(a.tobytes()),
        control=sha(b.convert("RGB").tobytes()),
        dpi=dpi,
    )
    return m, a, b


def match_words(first, second):
    pending = set(range(len(second)))
    checks = []
    for i, w in enumerate(first):
        region = bounds(w["quad"])
        hits = [
            j
            for j in sorted(pending)
            if overlap(region, bounds(second[j]["quad"])) >= 0.5
        ]
        if len(hits) != 1:
            checks.append({"index": i, "box": region, "reason": "missing_or_ambiguous"})
            continue
        j = hits[0]
        pending.remove(j)
        status = "agreement" if w["text"] == second[j]["text"] else "conflict"
        checks.append({"index": i, "control": j, "box": region, "reason": status})
    return checks + [
        {"control": j, "box": bounds(second[j]["quad"]), "reason": "omission"}
        for j in sorted(pending)
    ]


def split_paddle(a):
    # Dense drawings exceeded the CPU budget as a single request. Keep the unmodified
    # tiles with overlap, but assign each word to exactly one core by its centre.
    accepted = []
    for core in rects(a.size, 896):
        x, y, r, t = core
        left, top = max(0, x - 48), max(0, y - 48)
        crop = (left, top, min(a.width, r + 48), min(a.height, t + 48))
        words, raw = paddle(a.crop(crop))
        for w in words:
            q = [(u + left, v + top) for u, v in w["quad"]]
            l, b, h, d = bounds(q)
            if x <= (l + h) / 2 < r and y <= (b + d) / 2 < t:
                accepted.append(
                    dict(
                        w,
                        quad=q,
                        original_quad=w["quad"],
                        crop=crop,
                        core=core,
                        pixels=raw["pixels"],
                    )
                )
    return accepted, raw


def orient_control(im, m, words):
    # Diagnostic challenge using only Poppler pixels. No paddle hints or reference values.
    def score(ws):
        return sum(w["confidence"] >= 80 for w in ws)

    has_native = m["has_native"] if "has_native" in m else bool(m["native"]["glyphs"])
    has_raster = m["has_raster"] if "has_raster" in m else bool(m["raster"])
    if has_native or not has_raster or not words or score(words) * 4 >= len(words):
        return words, {}
    runs = [words] + [
        tesseract(im.rotate(-deg, expand=True), m["dpi"]) for deg in (90, 180, 270)
    ]
    votes = list(map(score, runs))
    ambiguous = not max(votes) or votes.count(max(votes)) != 1
    idx = 0 if ambiguous else votes.index(max(votes))
    angle = idx * 90
    tr = transform(m, m["dpi"], sha(ink(im).tobytes()), renderer=POP)
    _, oriented = region_view(im, tr, (0, 0, *im.size), angle)
    oriented["ambiguous"] = ambiguous
    chosen = copy.deepcopy(runs[idx])
    for w in chosen:
        address_word(oriented, w, "tesseract")
        w["original_quad"] = w["quad"]
        w["quad"] = [(p["x"] / 1e6, p["y"] / 1e6) for p in w["selector"]["polygon"]]
    return chosen, {"angle": angle, "votes": votes, "transform": oriented, "raw": runs}


def recognize(m, a, b, enabled=True):
    gaps = []
    require(
        sha(a.tobytes()) == m["rgba"]
        and sha(b.convert("RGB").tobytes()) == m["control"],
        "foreign_render",
    )
    first, second, raw = [], [], {}
    if enabled:
        try:
            # Bound dense text as well as vector drawings before the CPU-limited call.
            glyphs = (
                m["glyph_count"] if "glyph_count" in m else len(m["native"]["glyphs"])
            )
            if m["paths"] > 10000 or glyphs > 4000:
                first, raw = split_paddle(a)
                gaps.append("tile_edges")
            else:
                first, raw = paddle(a)
        except (ValueError, RuntimeError, TimeoutExpired):
            gaps.append("paddle_failed")
    else:
        gaps.append("missing_language")
    attempt = {}
    try:
        second = tesseract(b, m["dpi"])
        second, attempt = orient_control(b, m, second)
        if attempt:
            gaps.append("angle_review")
    except (ValueError, RuntimeError, TimeoutExpired):
        gaps.append("tesseract_failed")
    if not first or not second:
        gaps.append("ocr_empty")
    comparisons = match_words(first, second)
    if any(x["reason"] != "agreement" for x in comparisons):
        gaps.append("ocr_difference")
    if any(w["mixed"] for w in first + second):
        gaps.append("mixed_script")
    transforms = []
    for layer, words, im, renderer in [
        ("paddle", first, a, BINARY),
        ("tesseract", second, b, POP),
    ]:
        try:
            tr = transform(
                dict(m, size=list(im.size)),
                m["dpi"],
                sha(ink(im).tobytes()),
                renderer=renderer,
            )
            if "shared_decode" in m["gaps"]:
                tr["renderer"] = sha(b"Pillow RGBA")
            if layer == "tesseract" and attempt:
                transforms.append(attempt["transform"])
                continue
            transforms.append(tr)
            for w in words:
                address_word(tr, w, layer)
        except ValueError:
            gaps.append("ocr_geometry")
    uncovered = ink(a)
    draw = ImageDraw.Draw(uncovered)
    for w in first:
        draw.polygon([tuple(p) for p in w["quad"]], fill=0)
    missing = [r for r in rects(a.size) if uncovered.crop(r).getbbox()]
    if missing:
        gaps.append("ink_without_ocr")
    return {
        "paddle": first,
        "tesseract": second,
        "orientation": attempt,
        "checks": comparisons,
        "uncovered": missing,
        "gaps": sorted(set(gaps)),
        "transforms": transforms,
        "confidence": None,
        "independence_group": GROUPS,
        "engine": raw.get("layer", {}).get("engine"),
        "source": [m["rgba"], m["control"]],
        "status": "disputed" if gaps or m["gaps"] else "not_reviewed",
    }
