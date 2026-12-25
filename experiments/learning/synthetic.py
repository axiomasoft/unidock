"""Procedural ground truth only. No path for supplying external examples or labels."""

import random
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from experiments.learning.pricing import price
from adapters.wire import require, sha
from tools.learning.selection import Authority, partition
from tools.learning.store import publish, verified

SEED = 20261224
FONTS = {
    "train": [
        "dejavu/DejaVuSans",
        "dejavu/DejaVuSerif-Bold",
        "liberation/LiberationMono-Regular",
        "liberation/LiberationSans-Regular",
        "freefont/FreeSerif",
        "freefont/FreeSans",
    ],
    "validation": ["ubuntu/Ubuntu-R"],
    "probe": ["noto/NotoSerif-Regular", "gentium/Gentium-R"],
}
PROCESSORS = ("tesseract-numbers", "keras-comma")


def png(im):
    stream = BytesIO()
    im.save(stream, format="PNG")
    return stream.getvalue()


def source(image, box, family, part):
    raw = png(image)
    digest = sha(raw)
    return {
        "space": "procedural-08",
        "rev": digest,
        "snap": sha(["render/1", digest]),
        "part": part,
        "ref": "tile",
        "page": 1,
        "layer": "synthetic-rgb",
        "transform": sha(["identity", image.size]),
        "polygon": list(box),
        "crop_sha": sha(png(image.crop(box))),
        "original": digest,
        "family": family,
    }, raw


def render(split):
    for font_name in FONTS[split]:
        font_file = Path("/usr/share/fonts/truetype") / (font_name + ".ttf")
        family = "synthetic-08-" + font_name.split("/")[0]
        rng = random.Random(sha([SEED, font_name]))
        for i in range(48 if split == "train" else 24):
            kind = ("comma", "point", "integer", "comma", "point", "comma")[i % 6]
            if split == "probe" and i % 8 == 7:
                kind = "ambiguous"
            font = ImageFont.truetype(str(font_file), rng.randrange(25, 41))
            text = (
                f"{rng.randrange(10, 999)}"
                + {"comma": ",", "point": ".", "integer": "", "ambiguous": ","}[kind]
                + f"{rng.randrange(100):02}"
            )
            im = Image.new("RGB", (256, 112), "white")
            draw = ImageDraw.Draw(im)
            x = rng.randint(15, 48)
            draw.text((x, 71), text, fill=(30,) * 3, font=font, anchor="ls")
            expected = draw.textbbox((x, 71), text, font=font, anchor="ls")
            if kind == "ambiguous":
                draw.rectangle((0, 67, 255, 86), fill="white")
            if i % 4 == 1:
                im = im.filter(ImageFilter.GaussianBlur(1.0))
            if i % 3 == 0:
                for _ in range(65):
                    im.putpixel((rng.randrange(256), rng.randrange(112)), (143,) * 3)
            box = (6, 20, 250, 89)
            address, raw = source(im, box, family, "amount")
            yield {
                "expected": expected,
                "address": address,
                "raw": raw,
                "split": split,
                "font_sha": sha(font_file.read_bytes()),
                "truth": text if kind != "ambiguous" else None,
                "kind": kind,
                "variant": "noise" if i % 3 == 0 else "blur" if i % 4 == 1 else "clean",
            }


class Examples:
    def __init__(self, root, journal):
        self.root = root
        self.origins = {}
        self.records = {}
        self.permissions = {}
        self.journal = journal
        self.crops = set()
        self.probe = []
        for split in FONTS:
            for row in render(split):
                b = row["address"]
                require(b["crop_sha"] not in self.crops, "duplicate crop")
                self.crops.add(b["crop_sha"])
                self.add(b, row["raw"], split)
                if split == "probe":
                    self.probe.append(row)
                    continue
                self.label(row, "general", row["truth"], [b], PROCESSORS)
                if not any(r["purpose"] == "agelto" for r in self.records.values()):
                    note = Image.new("RGB", (90, 24), "white")
                    ImageDraw.Draw(note).text((2, 2), "x 1000", fill="black")
                    n, raw = source(note, (0, 0, 90, 24), b["family"], "note")
                    self.add(n, raw, split)
                    self.label(
                        row, "agelto", price(row["truth"], 1000), [b, n], ("scale",)
                    )
        self.groups = partition(self.origins)
        self.authority = Authority(
            self.records, self.permissions, self.origins, journal, root
        )

    def add(self, b, raw, split):
        require(b["original"] not in self.origins, "duplicate")
        self.origins[b["original"]] = {
            "cohort": "synthetic",
            "family": b["family"],
            "split": split,
            "address": sha(b),
        }
        publish(self.root, b["original"], {"page.png": raw})

    def label(self, row, purpose, label, basis, processors):
        target = basis[0]
        issue = sha([target, purpose])
        reviewer = "generator-oracle/1"
        r = {
            "target": target,
            "basis": basis,
            "label": label,
            "state": "fixed",
            "purpose": purpose,
            "family": target["family"],
            "split": row["split"],
            "reviewer": reviewer,
            "author": "synthetic-fixture",
            "proof": sha([reviewer, target, basis, label]),
            "observation": "unread",
            "reason": "synthetic_ground_truth",
            "method": "render/1",
            "font_sha": row["font_sha"],
            "seed": SEED,
        }
        self.records[issue] = r
        for processor in processors:
            scope = [issue, purpose, processor]
            self.permissions[sha(scope)] = {
                "scope": scope,
                "record": sha(r),
                "issuer": "owner-synthetic-trial",
                "expires": 1893456000,
            }

    def resolve(self, b):
        raw = verified(
            self.root / b["original"] / "page.png", b["original"]
        ).read_bytes()
        with Image.open(BytesIO(raw)) as im:
            require(sha(["identity", im.size]) == b["transform"], "transform")
            return png(im.crop(b["polygon"]))
