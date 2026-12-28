"""Pure 2D affine geometry, page-space transforms, polygon checks, and single-pass region views."""

from __future__ import annotations

import json
import math
import threading
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

from jsonschema import Draft202012Validator

from adapters.wire import encode, require, sha

ROOT = Path(__file__).resolve().parents[3]
SCHEMA = Draft202012Validator(json.loads((ROOT / "schemas/v1/transform.json").read_text(encoding="utf-8")))
IDENTITY = (1, 0, 0, 1, 0, 0)

_CONTROL_LOCK_CACHE_LOCK = threading.Lock()
_CONTROL_LOCK_SHA_CACHE: dict[tuple[str, int, int], str] = {}


def _cached_control_lock_sha() -> str:
    """Return process-cached SHA-256 of `engines/tesseract/control.lock` keyed by (path, mtime_ns, size)."""
    lock_path = ROOT / "engines/tesseract/control.lock"
    st = lock_path.stat()
    key = (str(lock_path), st.st_mtime_ns, st.st_size)
    cached = _CONTROL_LOCK_SHA_CACHE.get(key)
    if cached is not None:
        return cached
    with _CONTROL_LOCK_CACHE_LOCK:
        cached = _CONTROL_LOCK_SHA_CACHE.get(key)
        if cached is not None:
            return cached
        digest = sha(lock_path.read_bytes())
        _CONTROL_LOCK_SHA_CACHE.clear()
        _CONTROL_LOCK_SHA_CACHE[key] = digest
        return digest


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
    for g, h, i, j, k, ly in steps:
        a, b, c, d, e, f = (
            g * a + i * b,
            h * a + j * b,
            g * c + i * d,
            h * c + j * d,
            g * e + i * f + k,
            h * e + j * f + ly,
        )
    return a, b, c, d, e, f


def corners(rect):
    x, y, r, b = rect
    require(x < r and y < b and all(map(math.isfinite, rect)), "rectangle")
    return [(x, y), (r, y), (r, b), (x, b)]


def bounds(points):
    xs, ys = zip(*points, strict=False)
    return min(xs), min(ys), max(xs), max(ys)


def decimals(m):
    return [format(Decimal(str(x)).normalize(), "f") if x else "0" for x in m]


def _segments_intersect(a, b, c, d) -> bool:
    def _orient(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    o1, o2 = _orient(a, b, c), _orient(a, b, d)
    o3, o4 = _orient(c, d, a), _orient(c, d, b)
    return (o1 > 0) != (o2 > 0) and (o3 > 0) != (o4 > 0)


def polygon(points, size):
    """Validate simple non-self-intersecting polygon with 3..64 vertices (incl. 8-pt polygons)."""
    n = len(points)
    require(3 <= n <= 64, "polygon_vertex_count")
    out = []
    for x, y in points:
        require(0 <= x <= size[0] and 0 <= y <= size[1], "outside")
        out.append((round(x * 1e6), round(y * 1e6)))
    area2 = sum(out[i][0] * out[(i + 1) % n][1] - out[(i + 1) % n][0] * out[i][1] for i in range(n))
    require(area2 != 0, "degenerate_polygon")
    for i in range(n):
        a, b = out[i], out[(i + 1) % n]
        for j in range(i + 1, n):
            if j == i or j == (i + 1) % n or (i == 0 and j == n - 1):
                continue
            require(not _segments_intersect(a, b, out[j], out[(j + 1) % n]), "self_intersection")
    return [{"x": x, "y": y} for x, y in out]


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
        left, bot, right, top = a
        return min(left, right), min(bot, top), max(left, right), max(bot, top)

    a, b, c, d = norm(geo["media"])
    left, s, r, t = norm(raw)
    crop = max(a, left), max(b, s), min(c, r), min(d, t)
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


def _placement_steps(meta, hit, u, m):
    i = hit["ordinal"]
    h = hit["info"]
    ops = [a for a in meta["operators"] if a["op"] == "Image"]
    op = ops[i - 1]
    require(
        hit["page0"] + 1 == hit["placement"]["page"] == meta["page"] and " ".join(map(str, op["object"])) == h["id"],
        "image_identity",
    )
    mats = [("image", (1 / h["width"], 0, 0, -1 / h["height"], 0, 1))]
    mats += [(q["op"], q["matrix"]) for q in reversed(op["path"])]
    mats += [("UserUnit", (u, 0, 0, u, 0, 0))]
    placement = [
        step(
            f"img{j}" if j else "image_px",
            "pdf_pt" if j == len(mats) - 1 else f"img{j + 1}",
            name,
            mat,
            f"{h['id']} occurrence {i}",
        )
        for j, (name, mat) in enumerate(mats)
    ]
    full = chain(*(x[1] for x in mats), m)
    for xy, q in zip(corners((0, 0, h["width"], h["height"])), hit["placement"]["quad"], strict=False):
        require(math.dist(pt(full, xy), pt(meta["device"], q)) <= 1, "ctm_conflict")
    return f"image-{i}", placement


def transform(meta, dpi, ink, hit=None, renderer=None):
    if renderer is None:
        renderer = _cached_control_lock_sha()
    g = meta["geometry"]
    u = g["unit"]
    crop, m = device(g, dpi)
    pixels = [pt(m, (x * u, y * u)) for x, y in corners(crop)]
    require(
        all(abs(a - b) < 1.001 for a, b in zip(bounds(pixels)[2:], meta["size"], strict=False)),
        "buffer_mismatch",
    )
    region, placement = ("page", []) if hit is None else _placement_steps(meta, hit, u, m)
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
        "steps": [step("pdf_pt", "page_px", "render", m, "CropBox intersect MediaBox, nominal DPI")],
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


def _rotated_bounds(size, angle_deg):
    w, h = size
    rad = math.radians(angle_deg)
    ca, sa = abs(math.cos(rad)), abs(math.sin(rad))
    return max(1, math.ceil(w * ca + h * sa)), max(1, math.ceil(w * sa + h * ca))


def _region_transform_parts(rect, angle, skew, ratio, pad):
    x, y, r, b = rect
    x, y, r, b = math.floor(x), math.floor(y), math.ceil(r), math.ceil(b)
    crop_size = (max(1, r - x), max(1, b - y))
    rot_size = _rotated_bounds(crop_size, -angle)
    up_size = _rotated_bounds(rot_size, skew)
    size = (max(1, round(up_size[0] * ratio)), max(1, round(up_size[1] * ratio)))
    pad_l, pad_t, pad_r, pad_b = pad
    dst_size = (size[0] + pad_l + pad_r, size[1] + pad_t + pad_b)
    m_crop = (1, 0, 0, 1, -x, -y)
    m_rot = turn(angle, crop_size, rot_size)
    m_skew = turn(-skew, rot_size, up_size)
    m_scale = (size[0] / up_size[0], 0, 0, size[1] / up_size[1], 0, 0)
    m_pad = (1, 0, 0, 1, pad_l, pad_t)
    return (x, y, r, b), size, dst_size, (m_crop, m_rot, m_skew, m_scale, m_pad)


def region_view(im, tr, rect, angle, skew=0, ratio=1, pad=(0, 0, 0, 0)):
    """Single-pass fused Mitchell-Netravali remap replacing crop->rotate->deskew->resize->pad."""
    from adapters.ocr.geometry.dag import Affine2D
    from adapters.ocr.geometry.remap import fused_remap_single_pass

    polygon(corners(rect), im.size)
    box_i, size, dst_size, mats = _region_transform_parts(rect, angle, skew, ratio, pad)
    m_crop, m_rot, m_skew, m_scale, m_pad = mats
    fused = Affine2D(chain(*mats))
    view = fused_remap_single_pass(im, fused, dst_size, fill=255)

    result = deepcopy(tr)
    result["steps"] += [
        step("page_px", "crop", "crop", m_crop, str(box_i)),
        step("crop", "oriented", "clockwise", m_rot, str(angle)),
        step("oriented", "upright", "deskew", m_skew, str(skew)),
        step("upright", "resized", "resize", m_scale, str(size)),
        step("resized", "ocr_px", "padding", m_pad, str(pad)),
    ]
    result["angle_basis"] = "regional OCR single-pass Mitchell-Netravali, clockwise"
    SCHEMA.validate(result)
    return view, result


def region_view_dag(im, tr, rect, angle, skew=0, ratio=1, pad=(0, 0, 0, 0)):
    """Single-pass fused region view returning a validated `transform/2` DAG."""
    from adapters.ocr.geometry.dag import (
        Affine2D,
        TransformDag,
        TransformNode,
        validate_transform_dag,
    )

    view, _ = region_view(im, tr, rect, angle, skew=skew, ratio=ratio, pad=pad)
    box_i, _size, _dst_size, mats = _region_transform_parts(rect, angle, skew, ratio, pad)
    m_fused = Affine2D(chain(*mats))
    w_pt = max(1.0, (tr["crop"][2] - tr["crop"][0]) / 1e6)
    h_pt = max(1.0, (tr["crop"][3] - tr["crop"][1]) / 1e6)
    dag = TransformDag(
        page=tr["page"],
        region=tr["region"],
        renderer=tr["renderer"],
        raw_crop=list(tr["raw_crop"]),
        crop=list(tr["crop"]),
        user_unit=tr["user_unit"],
        rotate=tr["rotate"],
        dpi=tr["dpi"],
        buffer_px=list(view.size),
        branch_a={
            "evidence_rgb_sha256": sha(im.convert("RGB").tobytes()),
            "chromatic_mask_ratio": 0.0,
            "seal_detector_triggered": False,
            "seals_count": 0,
        },
        branch_b={
            "stamp_suppressed": False,
            "nmf_applied": False,
            "bg_normalized": True,
            "nick_lines_only": True,
        },
        orientation={
            "skew_deg": float(skew),
            "skew_method": "region_view",
            "quadrant_cw": int(angle) % 360,
            "margin_delta_p": 1.0,
            "ambiguous": False,
            "volume_consensus_applied": False,
        },
    )
    dag.add_node(
        TransformNode(
            id="n_crop_fused",
            parent=None,
            depth=0,
            source="page_px",
            target="ocr_px",
            level="crop_node",
            kind="affine",
            op="single_pass_mitchell_netravali",
            provenance=f"rect={box_i} angle={angle} skew={skew}",
            affine_fwd=m_fused,
        )
    )
    doc = dag.to_dict(w_pt, h_pt)
    validate_transform_dag(doc)
    return view, doc


__all__ = [
    "IDENTITY",
    "ROOT",
    "SCHEMA",
    "_cached_control_lock_sha",
    "address_word",
    "bounds",
    "chain",
    "corners",
    "decimals",
    "device",
    "inverse",
    "polygon",
    "pt",
    "region_view",
    "region_view_dag",
    "selector",
    "step",
    "transform",
    "turn",
]
