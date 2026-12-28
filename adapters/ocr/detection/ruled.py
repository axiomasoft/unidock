"""Ruled-grid utilities, exact cell math checks, and hybrid TSR facade."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any

from PIL import Image

from adapters.common.bbox import group_boxes_into_lines
from adapters.common.numeric import normalize_numeric_whitespace, parse_decimal_strict
from adapters.ocr.detection.channels.cv_lines import CV_MAX_COLS, CV_MAX_ROWS, extract_cv_lines
from adapters.ocr.detection.config import CellTokenNoisePolicy
from adapters.ocr.detection.filters import is_outer_drawing_frame as _is_outer_drawing_frame
from adapters.ocr.detection.grid import continuation, projection, rules
from adapters.ocr.detection.ink_assign import Token, assign_tokens_ink_aware, glue_unary_signs
from adapters.ocr.detection.milp.milp_tiling import score_grid_edges, solve_rectangular_tiling
from adapters.ocr.detection.table_orchestrator import (
    MAX_NESTED_DEPTH,
    TableDetectionOrchestrator,
    TableRecognitionPipeline,
    recognize_page_tables,
    recognize_table_grid,
)
from adapters.ocr.detection.table_orchestrator import (
    detect_borderless_band as _borderless_fallback,
)

_DEFAULT_CELL_TOKEN_NOISE_POLICY = CellTokenNoisePolicy()


def strokes(image: Image.Image, ratio: float) -> list[int]:
    """Axis projection peak detector with multi-block continuity check."""
    width = max(1, image.width // 45)
    pixels = image.resize((width, image.height), Image.Resampling.BOX).tobytes()
    groups: list[list[tuple[int, int]]] = []
    for pos in range(image.height):
        score = sum(p < 150 for p in pixels[pos * width : (pos + 1) * width])
        if score < max(3, ratio * width):
            continue
        if not groups or pos - groups[-1][-1][0] > 4:
            groups.append([])
        groups[-1].append((pos, score))
    peaks: list[tuple[int, int]] = []
    for g in groups:
        if g[-1][0] - g[0][0] >= 16:
            continue
        center = round(sum(x * n for x, n in g) / sum(n for _, n in g))
        strength = max(n for _, n in g)
        if peaks and center - peaks[-1][0] < 12:
            if strength > peaks[-1][1]:
                peaks[-1] = (center, strength)
        else:
            peaks.append((center, strength))
    return [x for x, _ in peaks]


def recover(previous: Sequence[int], xs: list[int], image: Image.Image, ys: Sequence[int]) -> list[int]:
    """Recover missing columns from a continuation header with physical evidence for each."""
    if not 4 <= len(xs) < len(previous) <= CV_MAX_COLS:
        return xs
    scale = (xs[-1] - xs[0]) / (previous[-1] - previous[0])
    if not 0.95 <= scale <= 1.05 or ys[1] - ys[0] < 16:
        return xs
    weak = rules(
        projection(image.crop((0, ys[0] + 4, image.width, ys[1] - 4)).transpose(Image.Transpose.TRANSPOSE)), 126
    )
    result: list[int] = []
    for v in previous:
        target = xs[0] + (v - previous[0]) * scale
        near = min(xs, key=lambda x: abs(x - target))
        if abs(near - target) > 16:
            matches = [x for x in weak if abs(x - target) <= 16]
            if len(matches) != 1:
                return xs
            (near,) = matches
        if result and near - result[-1] < 12:
            return xs
        result.append(near)
    return result if set(xs) <= set(result) and continuation(previous, result) else xs


def separator(image: Image.Image, x: int, a: int, b: int) -> bool | None:
    if b - a < 12 or x < 5 or x + 5 >= image.width:
        return None
    data = image.crop((x - 5, a + 4, x + 6, b - 4)).tobytes()
    dark = [min(data[i : i + 11]) < 156 for i in range(0, len(data), 11)]
    ratio = sum(dark) / len(dark)
    if ratio >= 0.65:
        return True
    if ratio <= 0.12:
        return False
    cols = [sum(255 - v for v in data[i::11]) / len(dark) for i in range(11)]
    if max(cols) < 140 and sum(cols) / 11 >= 14 and max(cols) < 3 * sum(cols) / 11:
        return False
    return None


def rectangles(vertical: Sequence[Sequence[bool | None]], horizontal: Sequence[Sequence[bool | None]]):
    n_rows, n_cols = len(vertical), (len(horizontal[0]) if horizontal else 0)
    if n_rows == 0 or n_cols == 0:
        return
    h_s = [
        [2.5 if horizontal[r][c] is True else (-2.5 if horizontal[r][c] is False else -0.1) for c in range(n_cols)]
        for r in range(1, n_rows)
    ]
    v_s = [
        [2.5 if vertical[r][c] is True else (-2.5 if vertical[r][c] is False else -0.1) for c in range(1, n_cols)]
        for r in range(n_rows)
    ]
    yield from solve_rectangular_tiling(h_s, v_s).rectangles


def detect(image: Image.Image, previous: Sequence[int] = (), *, tokens: Sequence[Any] = (), dpi: int = 300):
    """Detect ruled grid up to 128x512 via CV/LSD, stamp suppression, and rectangular tiling."""
    ev = extract_cv_lines(image, tokens=tokens, dpi=dpi, max_cols=CV_MAX_COLS, max_rows=CV_MAX_ROWS)
    xs, ys = [round(x) for x in ev.x_axes], [round(y) for y in ev.y_axes]
    no_ruled = not (2 <= len(xs) <= CV_MAX_COLS and 2 <= len(ys) <= CV_MAX_ROWS)
    is_frame = (not no_ruled) and _is_outer_drawing_frame(xs, ys, image.width, image.height)
    if no_ruled or is_frame:
        return _borderless_fallback(tokens, (0.0, 0.0, float(image.width), float(image.height)))
    restored = recover(previous, xs, ev.lines_bin, ys) if len(xs) >= 4 and len(ys) >= 4 else xs
    h_s, v_s = score_grid_edges(
        [float(x) for x in restored],
        [float(y) for y in ys],
        cv_h_probs=ev.h_probs,
        cv_v_probs=ev.v_probs,
        tokens=tokens,
    )
    tiling = solve_rectangular_tiling(h_s, v_s)
    cells = [
        dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[restored[c0], ys[r0], restored[c1], ys[r1]])
        for r0, r1, c0, c1 in tiling.rectangles
    ]
    return (
        restored,
        ys,
        cells,
        dict(
            vertical=ev.v_probs,
            horizontal=ev.h_probs,
            recovered=sorted(set(restored) - set(xs)),
            solver=tiling.backend,
            degraded_grid=tiling.degraded_grid,
            branch_b=ev.branch_b_summary,
        ),
    )


def detect_multi(
    image: Image.Image, *, tokens: Sequence[Any] = (), dpi: int = 300, operators: dict[str, Any] | None = None
):
    """Detect one or more independent ruled (or borderless) tables via TableDetectionOrchestrator."""
    return TableDetectionOrchestrator().detect_multi(image, tokens=tokens, operators=operators, dpi=dpi)


def ordered(hits):
    lines = group_boxes_into_lines(hits, lambda h: h[1])
    return dict(
        words=[i for ln in lines for i, _, _ in ln], text="\n".join(" ".join(s for _, _, s in ln) for ln in lines)
    )


def filter_cell_micro_specks(
    hits: Sequence[tuple[int, Sequence[float], str]],
    *,
    policy: CellTokenNoisePolicy = _DEFAULT_CELL_TOKEN_NOISE_POLICY,
) -> list[tuple[int, Sequence[float], str]]:
    """Drop tiny single-character alphanumeric OCR specks while keeping punctuation and operators."""
    if len(hits) < policy.min_hits:
        return list(hits)
    heights = sorted(max(1.0, float(b[3]) - float(b[1])) for _, b, _ in hits)
    h_med = heights[len(heights) // 2]
    out: list[tuple[int, Sequence[float], str]] = []
    for item in hits:
        _i, b, s = item
        txt = s.strip()
        h = float(b[3]) - float(b[1])
        if (
            len(txt) == 1
            and txt.isalnum()
            and h <= policy.max_speck_height_px
            and h < policy.max_speck_height_ratio * h_med
        ):
            continue
        out.append(item)
    return out


def assign(cells, hits, mode, *, noise_policy: CellTokenNoisePolicy = _DEFAULT_CELL_TOKEN_NOISE_POLICY):
    if not cells:
        return [h[0] for h in hits]
    clean_hits = filter_cell_micro_specks(hits, policy=noise_policy)
    res = assign_tokens_ink_aware(
        [{"box_px": tuple(float(v) for v in c["box"])} for c in cells],
        [Token(token_id=i, box=(float(b[0]), float(b[1]), float(b[2]), float(b[3])), text=s) for i, b, s in clean_hits],
    )
    hit_map = {i: (i, b, s) for i, b, s in clean_hits}
    for j, toks in res.cell_tokens.items():
        if toks:
            chosen: list[tuple[int | str, Sequence[float], str]] = []
            for t in toks:
                ids = t.all_ids()
                if len(ids) == 1 and isinstance(ids[0], int):
                    chosen.append(hit_map[ids[0]])
                else:
                    chosen.append((ids[-1], t.box, t.text))
            cells[j]["readings"][mode] = ordered(chosen)
    return [int(sid) for g in res.unassigned_gaps for sid in g.source_ids]


def number(text: str, *, unit_pattern: str | None = None) -> dict[str, str | None] | None:
    """Parse comma-decimal table numbers via canonical `adapters.common.numeric` (optional caller unit pattern)."""
    if not isinstance(text, str) or "\n" in text or len(text) > 80:
        return None
    norm = normalize_numeric_whitespace(text)
    if not norm:
        return None
    unit: str | None = None
    num_part = norm
    if unit_pattern is not None:
        m = re.fullmatch(r"(.+?)\s*(" + unit_pattern + r")", norm, re.I)
        if m:
            num_part, unit = m.group(1).strip(), m.group(2)
    if "." in num_part:
        return None
    if len(num_part) >= 2 and num_part[0] in ("+", "-") and num_part[1] == " ":
        num_part = num_part[0] + num_part[1:].lstrip()
    val = parse_decimal_strict(num_part, reject_ambiguous_three_digit=False, max_len=80)
    if val is None:
        return None
    return dict(value=format(val, "f"), unit=unit)


def compare(cell, *, unit_pattern=None):
    from adapters.ocr.arbitration.reading_arbiter import ReadingArbiter

    values: dict[tuple[Decimal, str] | str, list[str]] = defaultdict(list)
    for mode, reading in cell["readings"].items():
        text = reading["text"]
        parsed = number(text, unit_pattern=unit_pattern)
        key: tuple[Decimal, str] | str
        if parsed and parsed["value"] is not None:
            reading.update(parsed)
            key = Decimal(parsed["value"]), (parsed["unit"] or "").casefold()
        else:
            norm_key = " ".join(text.split())
            if unit_pattern is not None and re.fullmatch(unit_pattern, norm_key, re.I):
                reading["unit"] = norm_key
            key = norm_key
        values[key].append(mode)
    cell["alternatives"] = list(values.values())
    arb = ReadingArbiter().arbitrate(cell)
    cell["resolution"] = arb.to_resolution_dict()
    cell["conflict"] = len(values) > 1 and not arb.resolved_conflict
    cell["cross_engine"] = any("paddle" in m and len(m) > 1 for m in values.values())


def structure(cells, count):
    headers = defaultdict(list)
    bands: list[dict[str, Any]] = []
    for index, cell in enumerate(cells):
        a, b = cell["rows"]
        i, j = cell["columns"]
        if a < 6 and j == i + 1 and any(r["text"].strip() == str(i + 1) for r in cell["readings"].values()):
            headers[a].append(index)
        if i == 0 and j == 1 and b > a + 1:
            bands.append(dict(rows=[a, b], key_cell=index))
    header = next((row for row, hits in sorted(headers.items()) if len(hits) >= 0.6 * count), None)
    if header is not None:
        bands = [g for g in bands if int(g["rows"][0]) > header]
    return dict(column_index_row=header, row_groups=bands)


def products(cells):
    """Test adjacent unambiguous single-cell numbers with exact Decimal math."""
    groups: dict[int, dict[int, tuple[int, Decimal]]] = defaultdict(dict)
    for idx, cell in enumerate(cells):
        a, b = cell["rows"]
        i, j = cell["columns"]
        if b != a + 1 or j != i + 1 or cell["conflict"] or not cell["readings"]:
            continue
        reading = next(iter(cell["readings"].values()))
        if "value" in reading and not reading["unit"]:
            groups[a][i] = idx, Decimal(reading["value"])
    checks = []
    with localcontext() as ctx:
        ctx.prec = 256
        for row in groups.values():
            for i, (a, x) in row.items():
                if i + 1 in row and i + 2 in row:
                    b, y = row[i + 1]
                    c, z = row[i + 2]
                    try:
                        prod = x * y
                        status = (
                            "exact"
                            if prod == z
                            else ("rounded" if prod.quantize(z, rounding=ROUND_HALF_UP) == z else "mismatch")
                        )
                    except InvalidOperation:
                        status = "mismatch"
                    checks.append(dict(cells=[a, b, c], status=status))
    return checks


__all__ = [
    "MAX_NESTED_DEPTH",
    "TableDetectionOrchestrator",
    "TableRecognitionPipeline",
    "assign",
    "compare",
    "detect",
    "detect_multi",
    "filter_cell_micro_specks",
    "glue_unary_signs",
    "number",
    "ordered",
    "products",
    "recognize_page_tables",
    "recognize_table_grid",
    "recover",
    "rectangles",
    "separator",
    "strokes",
    "structure",
]
