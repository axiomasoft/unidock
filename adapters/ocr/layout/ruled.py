"""Ruled table hypotheses at 300 dpi. Coordinates are deskewed pixel edges."""

from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import re

from PIL import Image

from adapters.ocr.layout.grid import continuation, projection, rules


def strokes(image, ratio):
    # A rule is dark across many 45-pixel blocks, even when broken.
    width = max(1, image.width//45)
    pixels = image.resize((width, image.height), Image.Resampling.BOX).tobytes()
    groups = []
    for pos in range(image.height):
        score = sum(p < 150 for p in pixels[pos*width:(pos+1)*width])
        if score < max(3, ratio*width):
            continue
        if not groups or pos-groups[-1][-1][0] > 4:
            groups.append([])
        groups[-1].append((pos, score))
    peaks = []
    for group in groups:
        if group[-1][0]-group[0][0] >= 16:
            continue
        center = round(sum(x*n for x, n in group)/sum(n for _, n in group))
        strength = max(n for _, n in group)
        if peaks and center-peaks[-1][0] < 12:
            if strength > peaks[-1][1]:
                peaks[-1] = center, strength
        else:
            peaks.append((center, strength))
    return [x for x, _ in peaks]


def recover(previous, xs, image, ys):
    # A partial page may keep columns only in the first header band.
    # Require a matching exterior and physical evidence for EACH recovery.
    if not 4 <= len(xs) < len(previous) <= 64:
        return xs
    scale = (xs[-1]-xs[0])/(previous[-1]-previous[0])
    if not .95 <= scale <= 1.05 or ys[1]-ys[0] < 16:
        return xs
    strip = image.crop((0, ys[0]+4, image.width, ys[1]-4))
    weak = rules(projection(strip.transpose(Image.Transpose.TRANSPOSE)), 126)
    result = []
    for v in previous:
        target = xs[0] + (v-previous[0])*scale
        near = min(xs, key=lambda x: abs(x-target))
        if abs(near-target) > 16:
            matches = [x for x in weak if abs(x-target) <= 16]
            if len(matches) != 1:
                return xs
            near, = matches
        if result and near-result[-1] < 12:
            return xs
        result.append(near)
    return result if set(xs) <= set(result) and continuation(previous, result) else xs


def separator(image, x, a, b):
    # Observe continuity along the strip rather than ink density in its box.
    # Distinguish a broken border, blank area and ambiguous crossing text.
    if b-a < 12 or x < 5 or x+5 >= image.width:
        return None
    data = image.crop((x-5, a+4, x+6, b-4)).tobytes()
    dark = [min(data[i:i+11]) < 156 for i in range(0, len(data), 11)]
    ratio = sum(dark)/len(dark)
    if ratio >= .65:
        return True
    if ratio <= .12:
        return False
    # In a merged cell glyphs may cross the missing rule. A broad patch
    # without any single continuous dark stroke is weak evidence of a merge.
    columns = [sum(255-v for v in data[i::11])/len(dark) for i in range(11)]
    if max(columns) < 140 and sum(columns)/11 >= 14 and max(columns) < 3*sum(columns)/11:
        return False
    return None


def rectangles(vertical, horizontal):
    """Connect only across blank boundaries, then validate the whole rectangle."""
    height, width = len(vertical), len(horizontal[0])
    seen = set()
    for row in range(height):
        for col in range(width):
            if (row, col) in seen:
                continue
            todo = [(row, col)]
            group = set()
            valid = True
            while todo:
                y, x = todo.pop()
                if (y, x) in group:
                    continue
                group.add((y, x))
                for edge, u, v in (
                    (vertical[y][x], y, x-1), (vertical[y][x+1], y, x+1),
                    (horizontal[y][x], y-1, x), (horizontal[y+1][x], y+1, x),
                ):
                    if edge is None:
                        valid = False
                    elif not edge:
                        if 0 <= u < height and 0 <= v < width:
                            todo.append((u, v))
                        else:
                            valid = False
            seen.update(group)
            bottom = max(y for y, x in group)+1
            right = max(x for y, x in group)+1
            if (not valid or len(group) != (bottom-row)*(right-col)
                    or any(not row <= y < bottom or x < col for y, x in group)):
                continue
            # A U-shaped path around a remaining internal rule is not a span.
            if any((x > col and vertical[y][x]) or (y > row and horizontal[y][x])
                   for y, x in group):
                continue
            yield row, bottom, col, right


def detect(image, previous=()):
    transposed = image.transpose(Image.Transpose.TRANSPOSE)
    ys = strokes(image, .32)
    xs = strokes(transposed, .22)
    if not (4 <= len(xs) <= 64 and 4 <= len(ys) <= 256):
        return [], [], [], {}
    restored = recover(previous, xs, image, ys)
    vertical = [[separator(image, x, a, b) for x in restored] for a, b in zip(ys, ys[1:])]
    horizontal = [[separator(transposed, y, a, b) for a, b in zip(restored, restored[1:])]
                  for y in ys]
    cells = []
    for start, end, first, last in rectangles(vertical, horizontal):
        cells.append(dict(rows=[start, end], columns=[first, last], readings={},
                          box=[restored[first], ys[start], restored[last], ys[end]]))
    return restored, ys, cells, dict(vertical=vertical, horizontal=horizontal,
                                     recovered=sorted(set(restored)-set(xs)))


def ordered(hits):
    """Group word boxes into lines, preserving indexes for reading and audit."""
    lines = []
    for item in sorted(hits, key=lambda h: h[1][1]+h[1][3]):
        _, (_, top, _, bottom), _ = item
        if lines:
            _, (_, y, _, b), _ = lines[-1][0]
            if min(b, bottom)-max(y, top) >= .5*min(b-y, bottom-top):
                lines[-1].append(item)
                continue
        lines.append([item])
    for line in lines:
        line.sort(key=lambda h: h[1][0])
    return dict(words=[i for line in lines for i, _, _ in line],
                text="\n".join(" ".join(s for _, _, s in line) for line in lines))


def assign(cells, hits, mode):
    grouped = defaultdict(list)
    unused = []
    for item in hits:
        i, (x, y, r, b), _ = item
        area = (r-x)*(b-y)
        if area > 0:
            for j, cell in enumerate(cells):
                l, t, u, v = cell["box"]
                if not x < u or not y < v or r <= l or b <= t:
                    continue
                shared = (min(r, u)-max(x, l))*(min(b, v)-max(y, t))
                if shared >= .7*area:
                    grouped[j].append(item)
                    break
            else:
                unused.append(i)
        else:
            unused.append(i)
    for j, items in grouped.items():
        cells[j]["readings"][mode] = ordered(items)
    return unused


# Deliberately strict: no OCR substitutions, no guessing whether a dot is a
# decimal point or a grouping mark. Always retain the original reading.
# Unit patterns are domain-specific and must be supplied by the caller.
NUMBER = re.compile(r"([+−-]?) *([0-9]{1,3}(?: [0-9]{3})+|[0-9]+)(,[0-9]+)?")


def _number_regex(unit_pattern):
    if unit_pattern is None:
        return NUMBER
    return re.compile(r"([+−-]?) *([0-9]{1,3}(?: [0-9]{3})+|[0-9]+)(,[0-9]+)? *("+unit_pattern+r")?", re.I)


def number(text, *, unit_pattern=None):
    if "\n" in text or len(text) > 80:
        return None
    match = _number_regex(unit_pattern).fullmatch(
        text.strip().replace("\u00a0", " ").replace("\u202f", " ")
    )
    if not match:
        return None
    groups = match.groups()
    if unit_pattern is None:
        sign, whole, part = groups
        unit = None
    else:
        sign, whole, part, unit = groups
    raw = sign.replace("−", "-")+whole.replace(" ", "")+(part or "").replace(",", ".")
    return dict(value=format(Decimal(raw), "f"), unit=unit)


def compare(cell, *, unit_pattern=None):
    values = defaultdict(list)
    for mode, reading in cell["readings"].items():
        text = reading["text"]
        parsed = number(text, unit_pattern=unit_pattern)
        if parsed:
            reading.update(parsed)
            key = Decimal(parsed["value"]), (parsed["unit"] or "").casefold()
        else:
            key = " ".join(text.split())
            if unit_pattern is not None and re.fullmatch(unit_pattern, key, re.I):
                reading["unit"] = key
        values[key].append(mode)
    cell["alternatives"] = list(values.values())
    cell["conflict"] = len(values) > 1
    cell["cross_engine"] = any("paddle" in modes and len(modes) > 1 for modes in values.values())


def structure(cells, count):
    headers = defaultdict(list)
    bands = []
    for index, cell in enumerate(cells):
        a, b = cell["rows"]
        i, j = cell["columns"]
        if a < 6 and j == i+1 and any(r["text"].strip() == str(i+1) for r in cell["readings"].values()):
            headers[a].append(index)
        if i == 0 and j == 1 and b > a+1:
            bands.append(dict(rows=[a, b], key_cell=index))
    header = next((row for row, hits in sorted(headers.items()) if len(hits) >= .6*count), None)
    if header is not None:
        bands = [g for g in bands if g["rows"][0] > header]
    return dict(column_index_row=header, row_groups=bands)


def products(cells):
    """Only test adjacent unambiguous single-cell numbers. No total is inferred."""
    groups = defaultdict(dict)
    for idx, cell in enumerate(cells):
        a, b = cell["rows"]
        i, j = cell["columns"]
        if b != a+1 or j != i+1 or cell["conflict"] or not cell["readings"]:
            continue
        reading = next(iter(cell["readings"].values()))
        if "value" in reading and not reading["unit"]:
            groups[a][i] = idx, Decimal(reading["value"])
    checks = []
    with localcontext() as context:
        context.prec = 256
        for row in groups.values():
            for i, (a, x) in row.items():
                if i+1 in row and i+2 in row:
                    b, y = row[i+1]
                    c, z = row[i+2]
                    try:
                        prod = x * y
                        status = "exact" if prod == z else "mismatch"
                        if status == "mismatch" and prod.quantize(z, rounding=ROUND_HALF_UP) == z:
                            status = "rounded"
                    except InvalidOperation:
                        status = "mismatch"
                    checks.append(dict(cells=[a, b, c], status=status))
    return checks
