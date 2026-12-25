"""Page-space transforms on pixel edges. Only strictly convex quadrilaterals are emitted."""

import json
import math
from decimal import Decimal
from pathlib import Path

from jsonschema import Draft202012Validator

from adapters.wire import encode, require, sha

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = Draft202012Validator(
    json.loads((ROOT / "schemas/v1/transform.json").read_text())
)
IDENTITY = (1, 0, 0, 1, 0, 0)


def pt(m, p):
    a, b, c, d, e, f = m
    x, y = p
    return a * x + c * y + e, b * x + d * y + f


def inverse(m):
    a, b, c, d, e, f = m
    det = a * d - b * c
    require(all(map(math.isfinite, m)) and abs(det) > 1e-14, "singular")
    return (
        d / det,
        -b / det,
        -c / det,
        a / det,
        (c * f - d * e) / det,
        (b * e - a * f) / det,
    )


def chain(*steps):
    a, b, c, d, e, f = IDENTITY
    for g, h, i, j, k, l in steps:
        a, b, c, d, e, f = (
            g * a + i * b,
            h * a + j * b,
            g * c + i * d,
            h * c + j * d,
            g * e + i * f + k,
            h * e + j * f + l,
        )
    return a, b, c, d, e, f


def corners(rect):
    x, y, r, b = rect
    require(x < r and y < b and all(map(math.isfinite, rect)), "rectangle")
    return [(x, y), (r, y), (r, b), (x, b)]


def bounds(points):
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def polygon(points, size):
    require(len(points) == 4, "quad")
    out = []
    for x, y in points:
        require(0 <= x <= size[0] and 0 <= y <= size[1], "outside")
        out.append((round(x * 1e6), round(y * 1e6)))
    signs = []
    for i, (x, y) in enumerate(out):
        a, b = out[i - 1]
        c, d = out[(i + 1) % 4]
        signs.append((x - a) * (d - y) - (c - x) * (y - b))
    require(min(signs) > 0 or max(signs) < 0, "self_intersection")
    return [{"x": x, "y": y} for x, y in out]


def decimals(m):
    return [format(Decimal(str(x)).normalize(), "f") if x else "0" for x in m]


def step(source, target, op, m, basis):
    return {
        "source": source,
        "target": target,
        "op": op,
        "forward": decimals(m),
        "inverse": decimals(inverse(m)),
        "provenance": basis,
    }


def device(geo, dpi):
    u = geo["unit"]
    theta = geo["rotate"] % 360
    raw = geo["crop"]

    def norm(a):
        l, b, r, t = a
        return min(l, r), min(b, t), max(l, r), max(b, t)

    a, b, c, d = norm(geo["media"])
    l, s, r, t = norm(raw)
    crop = max(a, l), max(b, s), min(c, r), min(d, t)
    corners(crop)
    require(0 < u <= 75000 and theta in (0, 90, 180, 270), "pdf_geometry")
    x, y, r, t = [v * u for v in crop]
    m = {
        0: (1, 0, 0, -1, -x, t),
        90: (0, 1, 1, 0, -y, -x),
        180: (-1, 0, 0, 1, r, -y),
        270: (0, -1, -1, 0, t, r),
    }[theta]
    return crop, chain(m, (dpi / 72, 0, 0, dpi / 72, 0, 0))


def transform(meta, dpi, ink, hit=None, renderer=None):
    if renderer is None:
        renderer = sha((ROOT / "engines/tesseract/control.lock").read_bytes())
    g = meta["geometry"]
    u = g["unit"]
    crop, m = device(g, dpi)
    pixels = [pt(m, (x * u, y * u)) for x, y in corners(crop)]
    require(
        all(abs(a - b) < 1.001 for a, b in zip(bounds(pixels)[2:], meta["size"])),
        "buffer_mismatch",
    )
    placement = []
    region = "page"
    if hit is not None:
        i = hit["ordinal"]
        h = hit["info"]
        region = f"image-{i}"
        ops = [a for a in meta["operators"] if a["op"] == "Image"]
        op = ops[i - 1]
        require(
            hit["page0"] + 1 == hit["placement"]["page"] == meta["page"]
            and " ".join(map(str, op["object"])) == h["id"],
            "image_identity",
        )
        mats = [("image", (1 / h["width"], 0, 0, -1 / h["height"], 0, 1))]
        mats += [(q["op"], q["matrix"]) for q in reversed(op["path"])]
        mats += [("UserUnit", (u, 0, 0, u, 0, 0))]
        for j, (name, mat) in enumerate(mats):
            placement.append(
                step(
                    f"img{j}" if j else "image_px",
                    "pdf_pt" if j == len(mats) - 1 else f"img{j + 1}",
                    name,
                    mat,
                    f"{h['id']} occurrence {i}",
                )
            )
        full = chain(*(x[1] for x in mats), m)
        for xy, q in zip(
            corners((0, 0, h["width"], h["height"])), hit["placement"]["quad"]
        ):
            require(math.dist(pt(full, xy), pt(meta["device"], q)) <= 1, "ctm_conflict")
    result = {
        "v": 1,
        "page": meta["page"],
        "region": region,
        "renderer": renderer,
        "raw_crop": [round(v * 1e6) for v in g["crop"]],
        "crop": [round(v * 1e6) for v in crop],
        "rotate": g["rotate"] % 360,
        "user_unit": round(u * 1e6),
        "dpi": dpi,
        "scale": "UserUnit*DPI/72",
        "buffer_px": meta["size"],
        "rounding": "half-open-outward",
        "placement": placement,
        "steps": [
            step(
                "pdf_pt",
                "page_px",
                "render",
                m,
                "CropBox intersect MediaBox, nominal DPI",
            )
        ],
        "angle_basis": "PDF Rotate only",
        "ambiguous": False,
        "ink_check": ink,
    }
    SCHEMA.validate(result)
    return result


def selector(tr, layer, points):
    return {
        "page": tr["page"],
        "layer": layer,
        "transform": sha(encode(tr)),
        "polygon": polygon(points, tr["buffer_px"]),
    }


def address_word(tr, word, layer):
    steps = tr["steps"]
    q = word["quad"]
    for s in reversed(steps[1:]):
        q = [pt(list(map(float, s["inverse"])), p) for p in q]
    word["selector"] = selector(tr, layer, q)
    word["pdf_pt"] = [pt(list(map(float, steps[0]["inverse"])), p) for p in q]


def turn(angle, before, after):
    radians = math.radians(angle)
    c, s = math.cos(radians), math.sin(radians)
    c, s = (v if abs(v) > 1e-14 else 0 for v in (c, s))
    return chain(
        (1, 0, 0, 1, -before[0] / 2, -before[1] / 2),
        (c, s, -s, c, 0, 0),
        (1, 0, 0, 1, after[0] / 2, after[1] / 2),
    )


def region_view(im, tr, rect, angle, skew=0, ratio=1, pad=(0, 0, 0, 0)):
    from copy import deepcopy

    from PIL import Image, ImageOps

    polygon(corners(rect), im.size)
    x, y, r, b = rect
    x, y, r, b = math.floor(x), math.floor(y), math.ceil(r), math.ceil(b)
    crop = im.crop((x, y, r, b))
    rotated = crop.rotate(-angle, expand=True)
    upright = rotated.rotate(
        skew, expand=True, resample=Image.Resampling.BICUBIC, fillcolor="white"
    )
    size = tuple(round(n * ratio) for n in upright.size)
    view = ImageOps.expand(
        upright.resize(size, Image.Resampling.LANCZOS), border=pad, fill="white"
    )
    result = deepcopy(tr)
    result["steps"] += [
        step("page_px", "crop", "crop", (1, 0, 0, 1, -x, -y), str((x, y, r, b))),
        step(
            "crop",
            "oriented",
            "clockwise",
            turn(angle, crop.size, rotated.size),
            str(angle),
        ),
        step(
            "oriented",
            "upright",
            "deskew",
            turn(-skew, rotated.size, upright.size),
            str(skew),
        ),
        step(
            "upright",
            "resized",
            "resize",
            (size[0] / upright.width, 0, 0, size[1] / upright.height, 0, 0),
            str(size),
        ),
        step("resized", "ocr_px", "padding", (1, 0, 0, 1, *pad[:2]), str(pad)),
    ]
    result["angle_basis"] = "regional OCR trial, clockwise"
    SCHEMA.validate(result)
    return view, result
