"""Rotated two-line procedural cells. Known geometry, never estimated by the OCR."""

import random
import re
from collections import Counter
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from adapters.wire import require, sha
from tools.learning.store import publish, verified

from .cycle import Ledger, error
from .synthetic import FONTS, PROCESSORS, SEED, png, source

STUDY = "cells-18/2"
SIZE = (288, 104)
UNITS = ("руб.", "кг", "м", "шт.", "", "мм")


def label(rng):
    digits = "".join(rng.choices("01856893", k=3))
    number = (str(rng.randint(1, 99)) + " " if rng.randrange(2) else "") + digits
    if rng.randrange(3):
        number += f",{rng.randrange(100):02}"
    if rng.randrange(2):
        number = "-" + number
    unit = rng.choice(UNITS)
    return (number + " " + unit).rstrip()


def reason(truth, value):
    if value and "".join(c for c in truth if c.isalpha()) != "".join(
        c for c in value if c.isalpha()
    ):
        return "unit"
    return error(truth, value)


def tile(raw, turn, line):
    require(turn in (0, 90, 180, 270) and line in (0, 1), "cell geometry")
    with Image.open(BytesIO(raw)) as page:
        upright = page.rotate(turn, expand=True)
        require(upright.size == SIZE, "cell size")
        y = SIZE[1] // 2
        return upright.crop((0, y * line, SIZE[0], y * (line + 1)))


def cells(split, epoch, batch=None):
    require(
        (split == "probe" and epoch == 0 and batch is None)
        or (
            split == "train"
            and epoch in (1, 2)
            and isinstance(batch, str)
            and re.fullmatch("[0-9a-f]{32}", batch)
        ),
        "schedule",
    )
    for name in FONTS[split]:
        font = Path("/usr/share/fonts/truetype") / (name + ".ttf")
        family = "synthetic-08-" + name.split("/")[0]
        font_sha = sha(font.read_bytes())
        # Keep the original holdout fixed. Every new training run gets a fresh synthetic population.
        version = "cells-18/1" if split == "probe" else [STUDY, batch]
        rng = random.Random(sha([SEED, version, name, epoch]))
        for i in range(8 if split == "train" else 24):
            page = Image.new("RGB", SIZE, "white")
            turn = 90 * (i % 4)
            labels = []
            draw = ImageDraw.Draw(page)
            draw.rectangle((4, 4, 283, 99), outline=(110,) * 3)
            tilt = (0, 1, -2, 0, 2, -1)[i % 6]
            for line in (0, 1):
                index = i * 2 + line + epoch * 16
                text = label(rng)
                labels.append(text)
                size = (
                    rng.randint(14, 17) if not rng.randrange(4) else rng.randint(19, 24)
                )
                face = ImageFont.truetype(str(font), size)
                y = 52 * line
                point = (18, y + 32)
                left, top, right, bottom = draw.textbbox(
                    point, text, font=face, anchor="ls"
                )
                require(
                    12 <= left < right <= 274 and y + 8 <= top < bottom <= y + 43,
                    "clipped",
                )
                draw.text(
                    point,
                    text,
                    fill=(163 if index % 5 == 0 else 35,) * 3,
                    font=face,
                    anchor="ls",
                )
            if tilt:
                page = page.rotate(
                    tilt, resample=Image.Resampling.BICUBIC, fillcolor="white"
                )
            if rng.randrange(2):
                for _ in range(90):
                    page.putpixel((rng.randrange(288), rng.randrange(104)), (143,) * 3)
            if not rng.randrange(3):
                page = page.filter(ImageFilter.GaussianBlur(0.65))
            raw = png(page.rotate(-turn, expand=True))
            for line, text in enumerate(labels):
                strip = tile(raw, turn, line)
                box = (9, 6, 279, 46)
                address, original = source(strip, box, family, "cells-18")
                address.update(cell=sha(raw), turn_cw=turn, line=line, tilt_ccw=tilt)
                if split == "train":
                    address["population"] = batch
                yield {
                    "address": address,
                    "raw": original,
                    "cell": raw,
                    "truth": text,
                    "font_sha": font_sha,
                    "split": split,
                    "crop": strip.crop(box),
                }


class CellLedger(Ledger):
    """Retain the rotation source as well as the derived line used by the 08 authority."""

    def collect(self, row, observation, method):
        b = row["address"]
        require(
            row["split"] == "probe"
            or ("cell" in row and b["part"] == "cells-18" and b.get("population")),
            "synthetic cells only",
        )
        if "cell" in row:
            require(sha(row["cell"]) == b["cell"], "cell hash")
            require(
                png(tile(row["cell"], b["turn_cw"], b["line"])) == row["raw"],
                "cell transform",
            )
            publish(self.root.parent / "cells", b["cell"], {"page.png": row["cell"]})
        if not super().collect(row, observation, method):
            return False
        if row["split"] == "train":
            issue = sha([b, "general"])
            record = self.records[issue]
            record["reason"] = reason(row["truth"], observation)
            scope = [issue, "general", PROCESSORS[0]]
            grant = self.permissions[sha(scope)]
            grant["record"] = sha(record)
            second = [issue, "general", PROCESSORS[1]]
            self.permissions[sha(second)] = dict(grant, scope=second)
        return True

    def resolve(self, b):
        if "cell" in b:
            raw = verified(
                self.root.parent / "cells" / b["cell"] / "page.png", b["cell"]
            ).read_bytes()
            require(
                sha(png(tile(raw, b["turn_cw"], b["line"]))) == b["original"],
                "cell transform",
            )
        return super().resolve(b)


def components(rows, answers):
    # Whole lexical number only. Keep the sign, decimal comma and grouping spaces.
    pattern = re.compile(r"(-?[0-9]+(?: [0-9]{3})?(?:,[0-9]+)?)(?: ([а-яА-ЯёЁ]+[.]?))?")
    stats = Counter()
    for row in rows:
        number, unit = pattern.fullmatch(row["truth"]).groups()
        match = pattern.fullmatch(answers.get(row["address"]["crop_sha"]) or "")
        stats["numbers"] += 1
        stats["exact_numbers"] += bool(match and match[1] == number)
        if unit:
            stats["units"] += 1
            stats["exact_units"] += bool(match and match[2] == unit)
        if number.startswith("-"):
            stats["negative"] += 1
            stats["exact_negative"] += bool(match and match[1] == number)
        if "," in number:
            stats["decimals"] += 1
            stats["exact_decimals"] += bool(match and match[1] == number)
    return stats


def evaluate(rows, answers, baseline):
    changes = Counter()
    cells_ok = {}
    groups = {}
    lines = Counter()
    for row in rows:
        addr = row["address"]
        target = row["truth"]
        k = addr["crop_sha"]
        before = baseline.get(k) == target
        correct = answers.get(k) == target
        changes["gained"] += correct and not before
        changes["lost"] += before and not correct
        changes["correct"] += correct
        changes["assigned"] += 1
        if "cell" in addr:
            cell = addr["cell"]
            lines[cell, addr["line"]] += 1
            cells_ok[cell] = cells_ok.get(cell, True) and correct
            angle = str(addr["turn_cw"])
            group = groups.setdefault(angle, Counter())
            group["correct"] += correct
            group["assigned"] += 1
    require(
        lines == Counter((cell, i) for cell in cells_ok for i in (0, 1)),
        "incomplete cells",
    )
    return dict(
        changes,
        confirmed=0,
        cells=len(cells_ok),
        whole=sum(cells_ok.values()),
        by_known_turn=groups,
        errors=Counter(
            reason(r["truth"], answers.get(r["address"]["crop_sha"])) for r in rows
        ),
    )
