"""Private coordinator transport. The reader receives neither this channel nor a PG capability."""

import io
import json
import subprocess

from geometry import corners, selector
from jsonschema import Draft202012Validator
from layers import POP, ink, rects, tiles
from PIL import Image
from worker import ROOT, encode, require, sha, unique

ADDRESS = Draft202012Validator(
    json.loads((ROOT / "schemas/v1/address.json").read_text())
)


def packet(part, key, sel, data, codec="json1"):
    require(len(data) <= 1048576, "block_limit")
    return {
        "ref": f"{part}-{key}",
        "selector": sel,
        "sha": sha(data),
        "hex": data.hex(),
        "codec": codec,
    }


def record(part, key, sel, value):
    return packet(part, key, sel, encode({"v": 1, "kind": key, "records": [value]}))


def observations(m, a, b):
    n = m["page"]
    part = f"p{n}"
    require(
        m["transforms"] and "geometry" not in m["gaps"] and a.size == b.size,
        "unlocated_page",
    )
    tr = m["transforms"][0]
    require(tr["region"] == "page", "page_transform")
    control = dict(
        tr,
        renderer=tr["renderer"] if "shared_decode" in m["gaps"] else POP,
        ink_check=sha(ink(b).tobytes()),
    )

    def area(layer):
        return selector(tr, layer, corners((0, 0, *a.size)))

    layers = {
        k: v
        for k, v in m.items()
        if k not in ("native", "raster", "operators", "annotations", "transforms")
    }
    layers.update(
        glyph_count=len(m["native"]["glyphs"]),
        has_native=bool(m["native"]["glyphs"]),
        has_raster=bool(m["raster"]),
    )
    result = [record(part, "page", area("page"), layers)]
    for i, t in enumerate([*m["transforms"], control]):
        result.append(
            record(
                part,
                "trControl" if t is control else "tr" + str(i),
                selector(t, "transform", corners((0, 0, *a.size))),
                t,
            )
        )
    for k in ("raster", "operators", "annotations"):
        items = m[k] or []
        for offset in range(0, max(len(items), 1), 512):
            key = k if offset == 0 else f"{k}-{offset}"
            result.append(
                record(
                    part,
                    key,
                    area(k),
                    {
                        "items": items[offset : offset + 512],
                        "available": m[k] is not None,
                        "offset": offset,
                        "last": offset + 512 >= len(items),
                    },
                )
            )
    native = m["native"]
    for k, hidden in [("visible", False), ("hidden", True)]:
        glyphs = [g for g in native["glyphs"] if (g[3] or g[4]) == hidden]
        for offset in range(0, max(len(glyphs), 1), 768):
            group = glyphs[offset : offset + 768]
            key = k if offset == 0 else f"{k}-{offset}"
            result.append(
                record(
                    part,
                    key,
                    area(k),
                    {
                        "text": "".join(g[0] for g in group),
                        "fonts": native["fonts"],
                        "glyphs": group,
                        "offset": offset,
                        "last": offset + 768 >= len(glyphs),
                    },
                )
            )
    for label, im in [("darkline", a), ("poppler", b)]:
        for i, (rect, body) in enumerate(tiles(im)):
            result.append(
                packet(
                    part,
                    f"{label}{i}",
                    selector(
                        tr if label == "darkline" else control, label, corners(rect)
                    ),
                    body,
                    "png1",
                )
            )
    return result


def ocr_packets(n, o):
    part = f"p{n}"
    require(len(o["transforms"]) == 2, "unlocated_ocr")
    result = []
    for i, layer in enumerate(("paddle", "tesseract")):
        tr = o["transforms"][i]
        result.append(
            record(
                part,
                f"ocrtr{i}",
                selector(tr, "transform", corners((0, 0, *tr["buffer_px"]))),
                tr,
            )
        )
        for j, w in enumerate(o[layer]):
            if "selector" in w:
                result.append(record(part, f"{layer}{j}", w["selector"], w))
            else:
                result.append(
                    record(
                        part,
                        f"{layer}{j}",
                        selector(tr, "unlocated", corners((0, 0, *tr["buffer_px"]))),
                        {"gap": "invalid_quad", "raw": w},
                    )
                )
    for i, words in enumerate(o["orientation"].get("raw", [])):
        result.append(
            record(
                part,
                f"orientation{i}",
                selector(
                    o["transforms"][1],
                    "angle_votes",
                    corners((0, 0, *o["transforms"][0]["buffer_px"])),
                ),
                {"angle": i * 90, "words": words},
            )
        )
    result.append(
        record(
            part,
            "verdict",
            selector(tr, "comparison", corners((0, 0, *tr["buffer_px"]))),
            {
                k: v
                for k, v in o.items()
                if k not in ("paddle", "tesseract", "transforms", "orientation")
            }
            | {
                "angle": o["orientation"].get("angle"),
                "votes": o["orientation"].get("votes"),
            },
        )
    )
    return result


class Session:
    def __init__(self, path, plan, spec):
        self.opening = {
            "path": str(path),
            "sha": sha(path.read_bytes()),
            "inventory": plan,
            "spec": spec,
        }
        self.refs = {}
        self.start()

    def start(self):
        self.worker = subprocess.Popen(
            [ROOT / "target/debug/examples/pdf"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        self.base = self.send(self.opening)

    def send(self, value, cut=None):
        self.worker.stdin.write(encode(value) + b"\n")
        self.worker.stdin.flush()
        reply = self.worker.stdout.readline()
        if cut:
            require(
                not reply
                and self.worker.wait(timeout=10) == {"before": 81, "after": 82}[cut],
                "crash",
            )
            return
        require(reply, "coordinator_failed")
        return json.loads(reply, object_pairs_hook=unique)

    def call(self, op, **args):
        return self.send(dict(op=op, **args))

    def close(self):
        self.worker.stdin.close()
        require(self.worker.wait(timeout=10) == 0, "coordinator")

    def save(self, part, stage, packets, gap=None, cut=None):
        for p in packets:
            addr = dict(self.base, part=part, ref=p["ref"], selector=p["selector"])
            ADDRESS.validate(addr)
            self.refs[p["ref"]] = (addr, p["sha"])
        return self.send(
            {
                "op": "save",
                "stage": stage,
                "part": part,
                "packets": packets,
                "gap": gap,
                "cut": cut,
            },
            cut,
        )

    def read(self, key, internal=False):
        addr, want = self.refs[key]
        body = bytes.fromhex(
            self.call("input", key=key) if internal else self.call("read", address=addr)
        )
        require(sha(body) == want, "stored_proof")
        if body.startswith(b"\x89PNG"):
            im = Image.open(io.BytesIO(body))
            require(im.width <= 256 and im.height <= 256, "tile_limit")
            im.load()
            return im
        return json.loads(body, object_pairs_hook=unique)["records"][0]

    def image(self, n, layer, internal=False):
        part = f"p{n}"
        meta = self.read(part + "-page", internal)
        require(layer in ("darkline", "poppler"), "image_layer")
        transform_key = "-tr0" if layer == "darkline" else "-trControl"
        transform_sha = sha(encode(self.read(part + transform_key, internal)))
        out = Image.new("RGBA" if layer == "darkline" else "RGB", meta["size"])
        for i, (x, y, r, b) in enumerate(rects(out.size)):
            key = f"{part}-{layer}{i}"
            selector = self.refs[key][0]["selector"]
            require(
                selector["layer"] == layer and selector["transform"] == transform_sha,
                "foreign_tile",
            )
            tile = self.read(key, internal)
            require(tile.size == (r - x, b - y), "tile_size")
            out.paste(tile, (x, y))
        require(
            sha(out.tobytes()) == meta["rgba" if layer == "darkline" else "control"],
            "image_sha",
        )
        return out
