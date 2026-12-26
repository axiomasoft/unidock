"""Hybrid 3-channel TSR orchestrator (`tsr-grid/1`) and backward-compatible ruled-grid facade."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import re
from typing import Any

from PIL import Image

from adapters.ocr.contracts.evidence import EvidenceBundle
from adapters.ocr.layout.borderless import detect_borderless_grid
from adapters.ocr.layout.cv_lsd import CV_MAX_COLS, CV_MAX_ROWS, extract_cv_lines, normalize_channel_a_segments
from adapters.ocr.layout.grid import continuation, projection, rules
from adapters.ocr.layout.ink_assign import Token, assign_tokens_ink_aware, glue_unary_signs
from adapters.ocr.layout.milp_tiling import FusionWeights, fuse_axes, score_grid_edges, solve_rectangular_tiling
from adapters.ocr.layout.ruled_components import (
    is_outer_drawing_frame as _is_outer_drawing_frame,
    passes_table_quality_gate as _passes_table_quality_gate,
    ruled_component_tables as _ruled_component_tables,
)
from adapters.ocr.layout.tiling import to_pdf_mpt
from adapters.ocr.layout.tsr_tatr import ArchetypeConfig, TsrOnnxRuntime, classify_archetype, run_tatr_striped, split_merged_tables
from adapters.ocr.layout.verify_grid import build_cell_address, verify_tsr_grid

MAX_NESTED_DEPTH = 3
NUMBER = re.compile(r"([+−-]?) *([0-9]{1,3}(?: [0-9]{3})+|[0-9]+)(,[0-9]+)?")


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
    weak = rules(projection(image.crop((0, ys[0] + 4, image.width, ys[1] - 4)).transpose(Image.Transpose.TRANSPOSE)), 126)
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
    h_s = [[2.5 if horizontal[r][c] is True else (-2.5 if horizontal[r][c] is False else -0.1) for c in range(n_cols)] for r in range(1, n_rows)]
    v_s = [[2.5 if vertical[r][c] is True else (-2.5 if vertical[r][c] is False else -0.1) for c in range(1, n_cols)] for r in range(n_rows)]
    yield from solve_rectangular_tiling(h_s, v_s).rectangles


def _borderless_fallback(tokens: Sequence[Any], region_box: tuple[float, float, float, float]):
    """Detect borderless tables on tightly bounded vertical token bands (never full page)."""
    del region_box
    if len(tokens) < 6:
        return [], [], [], {}
    tok_objs = [t if hasattr(t, "box") else Token(token_id=t[0], box=tuple(float(v) for v in t[1]), text=t[2]) for t in tokens]
    heights = sorted(max(1.0, t.box[3] - t.box[1]) for t in tok_objs)
    h_med = heights[len(heights) // 2]
    ordered = sorted(tok_objs, key=lambda t: (t.box[1], t.box[0]))
    bands: list[list[Token]] = [[ordered[0]]]
    band_max_y = ordered[0].box[3]
    for tok in ordered[1:]:
        if tok.box[1] - band_max_y > max(2.8 * h_med, 24.0):
            bands.append([tok])
            band_max_y = tok.box[3]
        else:
            bands[-1].append(tok)
            if tok.box[3] > band_max_y:
                band_max_y = tok.box[3]
    best = None
    for band in bands:
        if len(band) < 6:
            continue
        bx0 = min(t.box[0] for t in band) - 4.0
        by0 = min(t.box[1] for t in band) - 4.0
        bx1 = max(t.box[2] for t in band) + 4.0
        by1 = max(t.box[3] for t in band) + 4.0
        bl = detect_borderless_grid(band, (bx0, by0, bx1, by1))
        if bl.status != "ok" or not bl.passed_alignment_test:
            continue
        if len(bl.x_axes) < 3 or len(bl.y_axes) < 3:
            continue
        xs = [round(x) for x in bl.x_axes]
        ys = [round(y) for y in bl.y_axes]
        h_s, v_s = score_grid_edges([float(x) for x in xs], [float(y) for y in ys], ws_h_probs=bl.h_probs, ws_v_probs=bl.v_probs, tokens=band)
        tiling = solve_rectangular_tiling(h_s, v_s)
        if len(tiling.rectangles) <= 1:
            continue
        populated_cols = {c0 for _r0, _r1, c0, _c1 in tiling.rectangles if any(xs[c0] <= 0.5 * (t.box[0] + t.box[2]) < xs[c0 + 1] for t in band)}
        if len(populated_cols) < 2:
            continue
        cells = [dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[xs[c0], ys[r0], xs[c1], ys[r1]]) for r0, r1, c0, c1 in tiling.rectangles]
        cand = (xs, ys, cells, dict(vertical=bl.v_probs, horizontal=bl.h_probs, recovered=[], solver=f"borderless_{tiling.backend}", degraded_grid=tiling.degraded_grid, branch_b={}))
        if best is None or len(cells) > len(best[2]):
            best = cand
    return best if best is not None else ([], [], [], {})


def detect(image: Image.Image, previous: Sequence[int] = (), *, tokens: Sequence[Any] = (), dpi: int = 300):
    """Detect ruled grid up to 128x512 via CV/LSD, stamp suppression, and rectangular tiling."""
    ev = extract_cv_lines(image, tokens=tokens, dpi=dpi, max_cols=CV_MAX_COLS, max_rows=CV_MAX_ROWS)
    xs, ys = [round(x) for x in ev.x_axes], [round(y) for y in ev.y_axes]
    no_ruled = not (2 <= len(xs) <= CV_MAX_COLS and 2 <= len(ys) <= CV_MAX_ROWS)
    is_frame = (not no_ruled) and _is_outer_drawing_frame(xs, ys, image.width, image.height)
    if no_ruled or is_frame:
        return _borderless_fallback(tokens, (0.0, 0.0, float(image.width), float(image.height)))
    restored = recover(previous, xs, ev.lines_bin, ys) if len(xs) >= 4 and len(ys) >= 4 else xs
    h_s, v_s = score_grid_edges([float(x) for x in restored], [float(y) for y in ys], cv_h_probs=ev.h_probs, cv_v_probs=ev.v_probs, tokens=tokens)
    tiling = solve_rectangular_tiling(h_s, v_s)
    cells = [dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[restored[c0], ys[r0], restored[c1], ys[r1]]) for r0, r1, c0, c1 in tiling.rectangles]
    return restored, ys, cells, dict(vertical=ev.v_probs, horizontal=ev.h_probs, recovered=sorted(set(restored) - set(xs)), solver=tiling.backend, degraded_grid=tiling.degraded_grid, branch_b=ev.branch_b_summary)


def detect_multi(image: Image.Image, *, tokens: Sequence[Any] = (), dpi: int = 300):
    """Detect one or more independent ruled (or borderless) tables using a single CV pass."""
    ev_full = extract_cv_lines(image, tokens=tokens, dpi=dpi, max_cols=CV_MAX_COLS, max_rows=CV_MAX_ROWS)
    comp_tables = _ruled_component_tables(ev_full, image.width, image.height, tokens)
    if comp_tables:
        return comp_tables
    xs, ys = [round(x) for x in ev_full.x_axes], [round(y) for y in ev_full.y_axes]
    no_ruled = not (2 <= len(xs) <= CV_MAX_COLS and 2 <= len(ys) <= CV_MAX_ROWS)
    is_frame = (not no_ruled) and _is_outer_drawing_frame(xs, ys, image.width, image.height)
    if no_ruled or is_frame:
        b_xs, b_ys, b_cells, b_diag = _borderless_fallback(tokens, (0.0, 0.0, float(image.width), float(image.height)))
        return [(b_xs, b_ys, b_cells, b_diag)] if b_cells else []
    h_s, v_s = score_grid_edges([float(x) for x in xs], [float(y) for y in ys], cv_h_probs=ev_full.h_probs, cv_v_probs=ev_full.v_probs, tokens=tokens)
    tiling = solve_rectangular_tiling(h_s, v_s)
    if not _passes_table_quality_gate(tiling.rectangles, xs, ys, tokens):
        return []
    cells = [dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[xs[c0], ys[r0], xs[c1], ys[r1]]) for r0, r1, c0, c1 in tiling.rectangles]
    return [(xs, ys, cells, dict(vertical=ev_full.v_probs, horizontal=ev_full.h_probs, recovered=[], solver=tiling.backend, degraded_grid=tiling.degraded_grid, branch_b=ev_full.branch_b_summary))]


def ordered(hits):
    lines = []
    for item in sorted(hits, key=lambda h: h[1][1] + h[1][3]):
        _, (_, top, _, bottom), _ = item
        if lines:
            _, (_, y, _, b), _ = lines[-1][0]
            if min(b, bottom) - max(y, top) >= 0.5 * min(b - y, bottom - top):
                lines[-1].append(item)
                continue
        lines.append([item])
    for line in lines:
        line.sort(key=lambda h: h[1][0])
    return dict(words=[i for ln in lines for i, _, _ in ln], text="\n".join(" ".join(s for _, _, s in ln) for ln in lines))


def assign(cells, hits, mode):
    if not cells:
        return [h[0] for h in hits]
    res = assign_tokens_ink_aware([{"box_px": tuple(float(v) for v in c["box"])} for c in cells], [Token(token_id=i, box=tuple(float(v) for v in b), text=s) for i, b, s in hits])
    hit_map = {i: (i, b, s) for i, b, s in hits}
    for j, toks in res.cell_tokens.items():
        if toks:
            cells[j]["readings"][mode] = ordered([hit_map[t.all_ids()[0]] if len(t.all_ids()) == 1 else (t.all_ids()[-1], t.box, t.text) for t in toks])
    return [int(sid) for g in res.unassigned_gaps for sid in g.source_ids]


def number(text, *, unit_pattern=None):
    if "\n" in text or len(text) > 80:
        return None
    pat = NUMBER if unit_pattern is None else re.compile(r"([+−-]?) *([0-9]{1,3}(?: [0-9]{3})+|[0-9]+)(,[0-9]+)? *(" + unit_pattern + r")?", re.I)
    match = pat.fullmatch(text.strip().replace("\u00a0", " ").replace("\u202f", " "))
    if not match:
        return None
    groups = match.groups()
    sign, whole, part, unit = (*groups, None) if unit_pattern is None else groups
    raw = sign.replace("−", "-") + whole.replace(" ", "") + (part or "").replace(",", ".")
    return dict(value=format(Decimal(raw), "f"), unit=unit)


def compare(cell, *, unit_pattern=None):
    from adapters.ocr.arbitration.reading_arbiter import ReadingArbiter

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
    arb = ReadingArbiter().arbitrate(cell)
    cell["resolution"] = arb.to_resolution_dict()
    cell["conflict"] = len(values) > 1 and not arb.resolved_conflict
    cell["cross_engine"] = any("paddle" in m and len(m) > 1 for m in values.values())


def structure(cells, count):
    headers = defaultdict(list)
    bands = []
    for index, cell in enumerate(cells):
        a, b = cell["rows"]
        i, j = cell["columns"]
        if a < 6 and j == i + 1 and any(r["text"].strip() == str(i + 1) for r in cell["readings"].values()):
            headers[a].append(index)
        if i == 0 and j == 1 and b > a + 1:
            bands.append(dict(rows=[a, b], key_cell=index))
    header = next((row for row, hits in sorted(headers.items()) if len(hits) >= 0.6 * count), None)
    if header is not None:
        bands = [g for g in bands if g["rows"][0] > header]
    return dict(column_index_row=header, row_groups=bands)


def products(cells):
    """Test adjacent unambiguous single-cell numbers with exact Decimal math."""
    groups = defaultdict(dict)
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
                        status = "exact" if prod == z else ("rounded" if prod.quantize(z, rounding=ROUND_HALF_UP) == z else "mismatch")
                    except InvalidOperation:
                        status = "mismatch"
                    checks.append(dict(cells=[a, b, c], status=status))
    return checks


def _vec_prob_grid(segments, x_axes: Sequence[float], y_axes: Sequence[float]):
    n_rows, n_cols = len(y_axes) - 1, len(x_axes) - 1
    h_p = [[0.0] * n_cols for _ in range(n_rows + 1)]
    v_p = [[0.0] * (n_cols + 1) for _ in range(n_rows)]
    for s in segments:
        if s.orientation == "H":
            r = min(range(len(y_axes)), key=lambda i: abs(y_axes[i] - s.coord))
            for c in range(n_cols):
                if min(s.x1, x_axes[c + 1]) - max(s.x0, x_axes[c]) >= 0.45 * max(1.0, x_axes[c + 1] - x_axes[c]):
                    h_p[r][c] = max(h_p[r][c], s.prob)
        else:
            c = min(range(len(x_axes)), key=lambda i: abs(x_axes[i] - s.coord))
            for r in range(n_rows):
                if min(s.y1, y_axes[r + 1]) - max(s.y0, y_axes[r]) >= 0.45 * max(1.0, y_axes[r + 1] - y_axes[r]):
                    v_p[r][c] = max(v_p[r][c], s.prob)
    return h_p, v_p


def recognize_table_grid(
    *, page: int = 1, table_id: str = "t0", image: Image.Image | None = None,
    tokens: Sequence[Token] = (), operators: dict[str, Any] | None = None, dpi: int = 300,
    table_box: Sequence[float] | None = None, page_size_px: Sequence[float] | None = None,
    curved: bool = False, tsr_runtime: TsrOnnxRuntime | None = None, tsr_runner: Callable[..., dict[str, Any]] | None = None,
    fusion_weights: FusionWeights = FusionWeights(), archetype_config: ArchetypeConfig = ArchetypeConfig(),
    highspy_module: Any | None = None, force_milp_timeout: bool = False, address_base: dict[str, Any] | None = None,
    table_path: Sequence[str] | None = None, nested_depth: int = 0,
    nested_extractor: Callable[[dict[str, Any], Sequence[Token], int], list[dict[str, Any]]] | None = None,
    pdf_to_px: Callable[[float, float], tuple[float, float]] | None = None, crop_box: Sequence[float] | None = None,
    explicit_x_axes: Sequence[float] = (), explicit_y_axes: Sequence[float] = (),
) -> tuple[dict[str, Any], list[EvidenceBundle]]:
    """Run the 3-channel hybrid TSR pipeline and return a verified `tsr-grid/1` document."""
    if nested_depth > MAX_NESTED_DEPTH:
        raise ValueError(f"nested_depth_exceeded:{nested_depth}")
    gaps: list[str] = []
    bundles: list[EvidenceBundle] = []
    path_seq = list(table_path) if table_path else [table_id]
    pw, ph = (float(image.width), float(image.height)) if image is not None else (
        (float(page_size_px[0]), float(page_size_px[1])) if page_size_px is not None
        else (max((t.box[2] for t in tokens), default=100.0) + 10.0, max((t.box[3] for t in tokens), default=100.0) + 10.0)
    )
    box = tuple(float(v) for v in table_box) if table_box is not None else (0.0, 0.0, pw, ph)

    ch_a = normalize_channel_a_segments(operators, pdf_to_px=pdf_to_px, dpi=dpi, crop_box=crop_box)
    vec_obs = ch_a.status == "ok"
    if image is not None:
        ch_b = extract_cv_lines(image, tokens=tokens, dpi=dpi)
        cv_x, cv_y, cv_h, cv_v = ch_b.x_axes, ch_b.y_axes, ch_b.h_probs, ch_b.v_probs
        cv_status, cv_segs = ("ok" if len(cv_x) >= 2 and len(cv_y) >= 2 else "unobserved"), len(ch_b.segments)
        stamp_suppressed = bool(ch_b.branch_b_summary.get("stamp_suppressed", False))
    else:
        cv_x, cv_y, cv_h, cv_v, cv_status, cv_segs, stamp_suppressed = (), (), (), (), "skipped", 0, False

    row_bounds = [(a, b) for a, b in zip(ch_a.y_axes_px or cv_y, (ch_a.y_axes_px or cv_y)[1:])]
    if tsr_runtime is not None or tsr_runner is not None:
        ch_c = run_tatr_striped(tsr_runtime or TsrOnnxRuntime(), image, box, row_bounds, curved=curved, runner=tsr_runner)
        tsr_x, tsr_y, tsr_h, tsr_v = ch_c.x_axes, ch_c.y_axes, ch_c.h_probs, ch_c.v_probs
        tsr_id, tsr_status, tsr_strips = ch_c.model_id, ch_c.status, ch_c.tiled_strips
        if ch_c.gap:
            gaps.append(ch_c.gap)
    else:
        tsr_x, tsr_y, tsr_h, tsr_v = (), (), (), ()
        tsr_id, tsr_status, tsr_strips = ("lore" if curved else "tatr_v1_1_all"), "skipped", 0

    bl = detect_borderless_grid(tokens, box) if (not vec_obs and len(cv_x) < 2) else None
    ws_x, ws_y = (bl.x_axes, bl.y_axes) if bl and bl.status == "ok" else ((), ())
    ws_h, ws_v = (bl.h_probs, bl.v_probs) if bl and bl.status == "ok" else ((), ())
    n_rows_est = max(1, len(ch_a.y_axes_px or cv_y or tsr_y or ws_y) - 1)
    x_axes = fuse_axes(list(ch_a.x_axes_px) + list(explicit_x_axes), cv_x, tsr_x, ws_x, axis_kind="x", tokens=tokens, dpi=dpi, n_rows=n_rows_est)
    y_axes = fuse_axes(list(ch_a.y_axes_px) + list(explicit_y_axes), cv_y, tsr_y, ws_y, axis_kind="y", tokens=tokens, dpi=dpi, n_rows=n_rows_est)
    if len(x_axes) < 2:
        x_axes = [box[0], max(box[0] + 20.0, box[2])]
    if len(y_axes) < 2:
        y_axes = [box[1], max(box[1] + 20.0, box[3])]

    vec_h, vec_v = _vec_prob_grid(ch_a.segments, x_axes, y_axes) if vec_obs else (None, None)
    h_s, v_s = score_grid_edges(
        x_axes, y_axes, vec_h_probs=vec_h, vec_v_probs=vec_v, vec_observed=vec_obs,
        cv_h_probs=cv_h, cv_v_probs=cv_v, tsr_h_probs=tsr_h, tsr_v_probs=tsr_v,
        ws_h_probs=ws_h, ws_v_probs=ws_v, tokens=tokens, weights=fusion_weights,
    )
    tiling = solve_rectangular_tiling(h_s, v_s, gamma_cont=fusion_weights.gamma_cont, highspy_module=highspy_module, force_timeout=force_milp_timeout)
    if tiling.degraded_grid:
        gaps.append("degraded_grid")

    px_to_pt = 72.0 / max(dpi, 1)
    x_mpt = [to_pdf_mpt(x * px_to_pt) for x in x_axes]
    y_mpt = [to_pdf_mpt(y * px_to_pt) for y in y_axes]
    raw_cells = [
        {
            "cell_id": f"{table_id}-r{r0}c{c0}", "rows": [r0, r1], "columns": [c0, c1],
            "rowspan": r1 - r0, "colspan": c1 - c0,
            "box_px": [x_axes[c0], y_axes[r0], x_axes[c1], y_axes[r1]],
            "pdf_mpt": [[x_mpt[c0], y_mpt[r0]], [x_mpt[c1], y_mpt[r0]], [x_mpt[c1], y_mpt[r1]], [x_mpt[c0], y_mpt[r1]]],
            "address": build_cell_address(address_base, table_path=path_seq, row=r0, col=c0),
        }
        for r0, r1, c0, c1 in tiling.rectangles
    ]
    ares = assign_tokens_ink_aware(raw_cells, tokens, h_wall_strength=tiling.h_edges, v_wall_strength=tiling.v_edges, x_axes=x_axes, y_axes=y_axes, page_image=image, dpi=dpi, address_base=address_base)
    bundles.extend(ares.evidence_bundles)

    cells_out: list[dict[str, Any]] = []
    for idx, rc in enumerate(raw_cells):
        state, text, dec = ares.cell_states[idx]
        ctoks = ares.cell_tokens[idx]
        cdoc: dict[str, Any] = {
            **rc, "state": state, "text": text, "decimal_value": dec,
            "token_ids": [sid for t in ctoks for sid in t.all_ids()],
            "gap_code": "cell_gap" if state == "gap" else None, "evidence_bundle_id": None,
        }
        if nested_extractor is not None:
            probe = nested_extractor(cdoc, ctoks, nested_depth + 1)
            if probe:
                if nested_depth >= MAX_NESTED_DEPTH:
                    gaps.append("nested_depth_exceeded")
                    cdoc["state"], cdoc["gap_code"] = "gap", "nested_depth_exceeded"
                else:
                    cdoc["nested_tables"] = probe
        cells_out.append(cdoc)

    n_rows_f, n_cols_f = len(y_axes) - 1, len(x_axes) - 1
    archetype = classify_archetype(
        (x_axes[0], y_axes[0], x_axes[-1], y_axes[-1]), (pw, ph), dpi=dpi,
        rows=n_rows_f, cols=n_cols_f, token_density=len(tokens) / max(1, n_rows_f * n_cols_f),
        has_border=vec_obs or cv_status == "ok", is_bottom_zone=y_axes[0] >= 0.75 * ph, config=archetype_config,
    )
    doc: dict[str, Any] = {
        "v": 1, "schema": "tsr-grid/1", "page": page, "table_id": table_id, "archetype": archetype, "dpi": dpi,
        "x_axes_px": [round(v, 3) for v in x_axes], "y_axes_px": [round(v, 3) for v in y_axes],
        "x_axes_mpt": x_mpt, "y_axes_mpt": y_mpt,
        "channels": {
            "vector": {"status": ch_a.status, "segments_used": len(ch_a.segments)},
            "cv_lsd": {"status": cv_status, "segments_used": cv_segs, "branch_b_stamp_suppressed": stamp_suppressed},
            "tsr_onnx": {"model_id": tsr_id, "status": tsr_status, "tiled_strips": tsr_strips},
            "borderless": {"status": bl.status if bl else "skipped", "rivers_count": len(bl.rivers) if bl else 0, "passed_alignment_test": bool(bl.passed_alignment_test) if bl else False},
        },
        "solver": {"backend": tiling.backend, "time_ms": round(tiling.time_ms, 3), "time_limit_s": tiling.time_limit_s, "threads": tiling.threads, "degraded_grid": tiling.degraded_grid, "objective": round(tiling.objective, 4)},
        "nested_depth": nested_depth, "cells": cells_out,
        "unassigned_gaps": [{"token_id": g.token_id, "text": g.text, "box_px": [round(v, 3) for v in g.box_px], "best_cost": g.best_cost, "runner_up_cost": g.runner_up_cost, "reason": g.reason, "evidence_bundle_id": g.evidence_bundle_id} for g in ares.unassigned_gaps],
        "invariants": {"passed": False, "uir": 0.0, "checks": {}, "violations": []}, "gaps": sorted(set(gaps)),
    }
    rep = verify_tsr_grid(doc, input_token_ids=[sid for t in tokens for sid in t.all_ids()], token_boxes=[t.box for t in tokens], table_image=image, dpi=dpi, address_base=address_base)
    bundles.extend(rep.evidence_bundles)
    return doc, bundles


def recognize_page_tables(page_box: Sequence[float], segments: Sequence[Any], tokens: Sequence[Token], *, page: int = 1, dpi: int = 300, gap_factor: float = 2.0, **kwargs: Any):
    """Split a page into distinct table regions via XY-Cut++ and recognize each as `tsr-grid/1`."""
    out = []
    for idx, rbox in enumerate(split_merged_tables(page_box, segments, tokens, gap_factor=gap_factor)):
        rtoks = [t for t in tokens if t.box[2] > rbox[0] and t.box[0] < rbox[2] and t.box[3] > rbox[1] and t.box[1] < rbox[3]]
        out.append(recognize_table_grid(page=page, table_id=f"p{page}-t{idx}", table_box=rbox, page_size_px=page_box[2:], tokens=rtoks, dpi=dpi, **kwargs))
    return out


__all__ = [
    "MAX_NESTED_DEPTH", "NUMBER", "assign", "compare", "detect", "glue_unary_signs",
    "number", "ordered", "products", "recognize_page_tables", "recognize_table_grid",
    "recover", "rectangles", "separator", "strokes", "structure",
]
