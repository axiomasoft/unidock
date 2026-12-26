"""Six hard `tsr-grid/1` invariants (incl. UIR), frozen `address/1` helper, schema check & GriTS_Top."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from PIL import Image

from adapters.ocr.contracts.evidence import EvidenceBundle, crop_evidence_png

ROOT = Path(__file__).resolve().parents[3]
TSR_GRID_SCHEMA = Draft202012Validator(
    json.loads((ROOT / "schemas/ocr/v1/tsr-grid.json").read_text(encoding="utf-8"))
)
ADDRESS_V1_SCHEMA = Draft202012Validator(
    json.loads((ROOT / "schemas/v1/address.json").read_text(encoding="utf-8"))
)

AXIS_MIN_SPACING_PT = 4.0
UIR_GLOBAL_MAX = 0.08
EMPTY_CELL_INK_MAX = 0.015
EMPTY_CELL_CC_MIN_PX = 25
DARK_INK_THRESHOLD = 175


@dataclass(frozen=True)
class VerificationReport:
    passed: bool
    uir: float
    checks: dict[str, bool]
    violations: tuple[str, ...]
    evidence_bundles: tuple[EvidenceBundle, ...]


def validate_tsr_grid_schema(doc: dict[str, Any]) -> None:
    """Validate a table document against `schemas/ocr/v1/tsr-grid.json`."""
    TSR_GRID_SCHEMA.validate(doc)


def _col_letters(index: int) -> str:
    n = index + 1
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def build_cell_address(
    address_base: dict[str, Any] | None,
    *,
    table_path: Sequence[str],
    row: int,
    col: int,
) -> dict[str, Any]:
    """Build schema-valid `address/1`; nested tables strictly use `nested_table_cell` + `path`."""
    base = {
        "v": 1,
        "space": str((address_base or {}).get("space", "default")),
        "rev": str((address_base or {}).get("rev", "rev0")),
        "snap": str((address_base or {}).get("snap", "snap0")),
        "part": str((address_base or {}).get("part", "ocr1")),
        "ref": str((address_base or {}).get("ref", f"{table_path[-1]}-r{row}c{col}")),
    }
    if len(table_path) > 1:
        addr = {
            **base,
            "selector": {
                "kind": "nested_table_cell",
                "path": [str(p) for p in table_path] + [f"r{row}", f"c{col}"],
            },
        }
    else:
        addr = {
            **base,
            "selector": {"cell": f"{_col_letters(col)}{row + 1}"},
        }
    ADDRESS_V1_SCHEMA.validate(addr)
    return addr


def _max_cc_area_dark(gray: Image.Image, box: tuple[int, int, int, int], *, threshold: int = DARK_INK_THRESHOLD) -> tuple[float, int]:
    x0, y0, x1, y1 = (int(round(v)) for v in box)
    # Inset by 3 px to avoid border lines along cell edges.
    ix0, iy0 = max(0, x0 + 3), max(0, y0 + 3)
    ix1, iy1 = min(gray.width, x1 - 3), min(gray.height, y1 - 3)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0, 0
    crop = gray.crop((ix0, iy0, ix1, iy1))
    w, h = crop.size
    data = crop.tobytes()
    total = w * h
    dark_count = sum(1 for v in data if v < threshold)
    if dark_count == 0:
        return 0.0, 0
    ink_ratio = dark_count / total
    visited = bytearray(total)
    max_cc = 0
    for idx in range(total):
        if data[idx] >= threshold or visited[idx]:
            continue
        visited[idx] = 1
        stack = [idx]
        cc = 0
        while stack:
            cur = stack.pop()
            cc += 1
            cy, cx = divmod(cur, w)
            for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                if 0 <= nx < w and 0 <= ny < h:
                    ni = ny * w + nx
                    if not visited[ni] and data[ni] < threshold:
                        visited[ni] = 1
                        stack.append(ni)
        if cc > max_cc:
            max_cc = cc
    return ink_ratio, max_cc


def _compute_global_uir(
    gray: Image.Image,
    x_axes: Sequence[float],
    y_axes: Sequence[float],
    token_boxes: Sequence[tuple[float, float, float, float]],
    *,
    threshold: int = DARK_INK_THRESHOLD,
) -> float:
    w, h = gray.size
    if not x_axes or not y_axes:
        return 0.0
    x_lo, x_hi = max(0, int(round(x_axes[0]))), min(w, int(round(x_axes[-1])))
    y_lo, y_hi = max(0, int(round(y_axes[0]))), min(h, int(round(y_axes[-1])))
    if x_hi <= x_lo or y_hi <= y_lo:
        return 0.0
    data = gray.tobytes()
    axis_x = [int(round(x)) for x in x_axes]
    axis_y = [int(round(y)) for y in y_axes]
    row_mask = bytearray(h)
    for ay in axis_y:
        for dy in range(-3, 4):
            if 0 <= ay + dy < h:
                row_mask[ay + dy] = 1
    col_mask = bytearray(w)
    for ax in axis_x:
        for dx in range(-3, 4):
            if 0 <= ax + dx < w:
                col_mask[ax + dx] = 1

    cov = bytearray(w * h)
    for bx0, by0, bx1, by1 in token_boxes:
        cx0, cy0 = max(x_lo, int(bx0) - 2), max(y_lo, int(by0) - 2)
        cx1, cy1 = min(x_hi, int(bx1) + 2), min(y_hi, int(by1) + 2)
        for yy in range(cy0, cy1):
            row = yy * w
            for xx in range(cx0, cx1):
                cov[row + xx] = 1

    total_ink = 0
    uncovered_ink = 0
    for yy in range(y_lo, y_hi):
        if row_mask[yy]:
            continue
        row = yy * w
        for xx in range(x_lo, x_hi):
            if col_mask[xx]:
                continue
            if data[row + xx] < threshold:
                total_ink += 1
                if not cov[row + xx]:
                    uncovered_ink += 1
    if total_ink == 0:
        return 0.0
    return uncovered_ink / total_ink


def verify_tsr_grid(
    grid_doc: dict[str, Any],
    *,
    input_token_ids: Sequence[int | str] = (),
    token_boxes: Sequence[tuple[float, float, float, float]] = (),
    table_image: Image.Image | None = None,
    dpi: int = 300,
    address_base: dict[str, Any] | None = None,
    mutate_empty_ink_to_gap: bool = True,
    enforce_schema: bool = True,
) -> VerificationReport:
    """Enforce all 6 hard `tsr-grid/1` invariants before emitting blocks."""
    violations: list[str] = []
    bundles: list[EvidenceBundle] = []
    x_axes = grid_doc.get("x_axes_px", [])
    y_axes = grid_doc.get("y_axes_px", [])
    x_mpt = grid_doc.get("x_axes_mpt", [])
    y_mpt = grid_doc.get("y_axes_mpt", [])
    n_cols = max(0, len(x_axes) - 1)
    n_rows = max(0, len(y_axes) - 1)
    cells = grid_doc.get("cells", [])

    # 1. Full exact rectangular tiling.
    tiling_ok = n_rows > 0 and n_cols > 0 and len(cells) > 0
    covered = [[0] * n_cols for _ in range(n_rows)] if tiling_ok else []
    for cell in cells:
        r0, r1 = cell["rows"]
        c0, c1 = cell["columns"]
        if not (0 <= r0 < r1 <= n_rows and 0 <= c0 < c1 <= n_cols):
            tiling_ok = False
            continue
        for r in range(r0, r1):
            for c in range(c0, c1):
                covered[r][c] += 1
    if tiling_ok and any(covered[r][c] != 1 for r in range(n_rows) for c in range(n_cols)):
        tiling_ok = False
    if not tiling_ok:
        violations.append("tsr_topology_invalid")

    # 2. Monotonic axes (>= 4 pt).
    min_px = AXIS_MIN_SPACING_PT * (dpi / 72.0) - 1e-6
    mono_ok = (
        len(x_axes) >= 2 and len(y_axes) >= 2
        and all((b - a) >= min_px for a, b in zip(x_axes, x_axes[1:]))
        and all((b - a) >= min_px for a, b in zip(y_axes, y_axes[1:]))
        and len(x_mpt) == len(x_axes) and len(y_mpt) == len(y_axes)
        and all((b - a) >= 4000 for a, b in zip(x_mpt, x_mpt[1:]))
        and all((b - a) >= 4000 for a, b in zip(y_mpt, y_mpt[1:]))
    )
    if not mono_ok:
        violations.append("monotonic_axes_invalid")

    # 3. Span balance.
    span_ok = True
    area_sum = 0
    for cell in cells:
        r0, r1 = cell["rows"]
        c0, c1 = cell["columns"]
        if cell["rowspan"] != (r1 - r0) or cell["colspan"] != (c1 - c0):
            span_ok = False
        area_sum += cell["rowspan"] * cell["colspan"]
    if area_sum != n_rows * n_cols:
        span_ok = False
    if not span_ok:
        violations.append("span_balance_invalid")

    # 4. Token conservation (each input token exactly once across cells union unassigned_gaps).
    assigned_ids: list[int | str] = []
    for cell in cells:
        assigned_ids.extend(cell.get("token_ids", []))
    for g in grid_doc.get("unassigned_gaps", []):
        assigned_ids.append(g["token_id"])
    tok_ok = True
    if input_token_ids:
        expected = sorted(str(t) for t in input_token_ids)
        observed = sorted(str(t) for t in assigned_ids)
        if expected != observed:
            tok_ok = False
            violations.append("token_conservation_violated")

    # 5. Uncovered Ink Ratio (UIR) and empty-cell ink prohibition.
    uir = 0.0
    uir_ok = True
    if table_image is not None:
        gray = table_image if table_image.mode == "L" else table_image.convert("L")
        uir = _compute_global_uir(gray, x_axes, y_axes, token_boxes)
        if uir > UIR_GLOBAL_MAX:
            uir_ok = False
            violations.append("uir_exceeded")
        for cell in cells:
            if cell.get("state") == "empty":
                ink_ratio, max_cc = _max_cc_area_dark(gray, tuple(cell["box_px"]))
                if ink_ratio > EMPTY_CELL_INK_MAX or max_cc >= EMPTY_CELL_CC_MIN_PX:
                    eff_dpi = max(300, min(400, int(dpi)))
                    bx0, by0, bx1, by1 = (int(round(v)) for v in cell["box_px"])
                    png, size, _ = crop_evidence_png(
                        gray,
                        (max(0, bx0), max(0, by0), min(gray.width, max(bx0 + 1, bx1)), min(gray.height, max(by0 + 1, by1))),
                        dpi=eff_dpi,
                    )
                    bundle = EvidenceBundle.create(
                        address=cell.get("address") or dict(address_base or {"page": 1, "layer": "tsr"}),
                        png_bytes=png,
                        image_size=size,
                        dpi=eff_dpi,
                        conflict_card={"kind": "uncovered_ink_ocr_miss", "ink_ratio": round(ink_ratio, 4), "max_cc_px": max_cc},
                    )
                    bundles.append(bundle)
                    if mutate_empty_ink_to_gap:
                        cell["state"] = "gap"
                        cell["gap_code"] = "uncovered_ink_ocr_miss"
                        cell["evidence_bundle_id"] = bundle.bundle_id
                    else:
                        uir_ok = False
                        violations.append(f"empty_cell_has_ink:{cell['cell_id']}")

    # 6. Strict 4 states & valid address/1 on every cell.
    states_ok = True
    for cell in cells:
        st = cell.get("state")
        if st not in ("value", "empty", "absent", "gap"):
            states_ok = False
            continue
        dec = cell.get("decimal_value")
        if dec is not None:
            try:
                val = Decimal(dec)
                if val == 0 and st != "value":
                    states_ok = False
            except Exception:
                states_ok = False
        if st == "gap" and not cell.get("gap_code"):
            states_ok = False
        addr = cell.get("address")
        if not isinstance(addr, dict) or not ADDRESS_V1_SCHEMA.is_valid(addr):
            states_ok = False
    if not states_ok:
        violations.append("four_states_or_address_invalid")

    checks = {
        "tiling": tiling_ok,
        "monotonic_axes": mono_ok,
        "span_balance": span_ok,
        "token_conservation": tok_ok,
        "uir_check": uir_ok,
        "four_states": states_ok,
    }
    passed = all(checks.values())
    grid_doc["invariants"] = {
        "passed": passed,
        "uir": round(min(1.0, max(0.0, uir)), 6),
        "checks": checks,
        "violations": list(violations),
    }
    if enforce_schema:
        validate_tsr_grid_schema(grid_doc)
    return VerificationReport(passed, uir, checks, tuple(violations), tuple(bundles))


def compute_grits_top(
    pred_cells: Sequence[tuple[int, int, int, int]],
    pred_shape: tuple[int, int],
    true_cells: Sequence[tuple[int, int, int, int]],
    true_shape: tuple[int, int],
) -> float:
    """Compute factored 2D topology similarity (`GriTS_Top in [0, 1]`) over `(r0, r1, c0, c1)` cells."""
    pr, pc = pred_shape
    tr, tc = true_shape
    if pr <= 0 or pc <= 0 or tr <= 0 or tc <= 0:
        return 0.0
    p_map: dict[tuple[int, int], tuple[int, int]] = {}
    for r0, r1, c0, c1 in pred_cells:
        rs, cs = r1 - r0, c1 - c0
        for r in range(r0, r1):
            for c in range(c0, c1):
                p_map[(r, c)] = (rs, cs)
    t_map: dict[tuple[int, int], tuple[int, int]] = {}
    for r0, r1, c0, c1 in true_cells:
        rs, cs = r1 - r0, c1 - c0
        for r in range(r0, r1):
            for c in range(c0, c1):
                t_map[(r, c)] = (rs, cs)

    def _span_iou(a: tuple[int, int], b: tuple[int, int]) -> float:
        ra, ca = a
        rb, cb = b
        inter = min(ra, rb) * min(ca, cb)
        union = ra * ca + rb * cb - inter
        return (inter / union) if union > 0 else 0.0

    # Factored greedy/exact alignment on row and col indices (exact equality when shapes match).
    if pr == tr and pc == tc:
        score = sum(_span_iou(p_map.get((r, c), (0, 0)), t_map.get((r, c), (0, 0))) for r in range(tr) for c in range(tc))
        return score / (tr * tc)

    # General factored 2D LCS-style DP on row profiles & col profiles.
    def _lcs_indices(a_len: int, b_len: int, sim_fn) -> list[tuple[int, int]]:
        dp = [[0.0] * (b_len + 1) for _ in range(a_len + 1)]
        for i in range(a_len):
            for j in range(b_len):
                match = dp[i][j] + sim_fn(i, j)
                dp[i + 1][j + 1] = max(match, dp[i][j + 1], dp[i + 1][j])
        pairs: list[tuple[int, int]] = []
        i, j = a_len, b_len
        while i > 0 and j > 0:
            if dp[i][j] == dp[i - 1][j - 1] + sim_fn(i - 1, j - 1):
                pairs.append((i - 1, j - 1))
                i -= 1
                j -= 1
            elif dp[i - 1][j] >= dp[i][j - 1]:
                i -= 1
            else:
                j -= 1
        pairs.reverse()
        return pairs

    r_pairs = _lcs_indices(pr, tr, lambda i, j: sum(_span_iou(p_map.get((i, c), (0, 0)), t_map.get((j, c), (0, 0))) for c in range(min(pc, tc))) / max(pc, tc))
    c_pairs = _lcs_indices(pc, tc, lambda i, j: sum(_span_iou(p_map.get((r, i), (0, 0)), t_map.get((r, j), (0, 0))) for r in range(min(pr, tr))) / max(pr, tr))
    num = sum(_span_iou(p_map.get((ri, ci), (0, 0)), t_map.get((rj, cj), (0, 0))) for ri, rj in r_pairs for ci, cj in c_pairs)
    denom = max(pr * pc, tr * tc)
    return num / denom
