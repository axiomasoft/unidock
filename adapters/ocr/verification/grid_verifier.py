"""Plugin-based `tsr-grid/1` invariants (incl. UIR) and schema validation."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from jsonschema import Draft202012Validator
from PIL import Image

from adapters.common.cc import connected_components_dark
from adapters.ocr.contracts.evidence import EvidenceBundle, crop_evidence_png
from adapters.ocr.verification.grid_metrics import (
    ADDRESS_V1_SCHEMA,
    build_cell_address,
    compute_grits_top,
    is_valid_address_v1,
)

ROOT = Path(__file__).resolve().parents[3]
TSR_GRID_SCHEMA = Draft202012Validator(json.loads((ROOT / "schemas/ocr/v1/tsr-grid.json").read_text(encoding="utf-8")))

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


@dataclass(frozen=True)
class GridCheckContext:
    grid_doc: dict[str, Any]
    x_axes: Sequence[float]
    y_axes: Sequence[float]
    x_mpt: Sequence[int]
    y_mpt: Sequence[int]
    n_rows: int
    n_cols: int
    cells: Sequence[dict[str, Any]]
    input_token_ids: Sequence[int | str]
    token_boxes: Sequence[tuple[float, float, float, float]]
    table_image: Image.Image | None
    dpi: int
    address_base: dict[str, Any] | None
    mutate_empty_ink_to_gap: bool


@dataclass(frozen=True)
class GridCheckOutcome:
    name: str
    passed: bool
    violations: tuple[str, ...] = ()
    bundles: tuple[EvidenceBundle, ...] = ()
    uir: float = 0.0


class GridInvariantCheck(Protocol):
    name: str

    def evaluate(self, ctx: GridCheckContext) -> GridCheckOutcome: ...


def validate_tsr_grid_schema(doc: dict[str, Any]) -> None:
    """Validate a table document against `schemas/ocr/v1/tsr-grid.json`."""
    TSR_GRID_SCHEMA.validate(doc)


def _max_cc_area_dark(
    gray: Image.Image, box: tuple[int, int, int, int], *, threshold: int = DARK_INK_THRESHOLD
) -> tuple[float, int]:
    x0, y0, x1, y1 = (int(round(v)) for v in box)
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
    comps = connected_components_dark(data, w, h, thresh=threshold, connectivity=4, min_area=1)
    return dark_count / total, max((c.area for c in comps), default=0)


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
    row_mask = bytearray(h)
    for ay in (int(round(y)) for y in y_axes):
        for dy in range(-3, 4):
            if 0 <= ay + dy < h:
                row_mask[ay + dy] = 1
    col_mask = bytearray(w)
    for ax in (int(round(x)) for x in x_axes):
        for dx in range(-3, 4):
            if 0 <= ax + dx < w:
                col_mask[ax + dx] = 1
    cov = bytearray(w * h)
    for bx0, by0, bx1, by1 in token_boxes:
        cx0, cy0 = max(x_lo, int(bx0) - 2), max(y_lo, int(by0) - 2)
        cx1, cy1 = min(x_hi, int(bx1) + 2), min(y_hi, int(by1) + 2)
        for yy in range(cy0, cy1):
            row = yy * w
            cov[row + cx0 : row + cx1] = b"\x01" * max(0, cx1 - cx0)
    total_ink = uncovered_ink = 0
    for yy in range(y_lo, y_hi):
        if row_mask[yy]:
            continue
        row = yy * w
        for xx in range(x_lo, x_hi):
            if col_mask[xx] or data[row + xx] >= threshold:
                continue
            total_ink += 1
            if not cov[row + xx]:
                uncovered_ink += 1
    return (uncovered_ink / total_ink) if total_ink else 0.0


class TilingInvariantCheck:
    name = "tiling"

    def evaluate(self, ctx: GridCheckContext) -> GridCheckOutcome:
        ok = ctx.n_rows > 0 and ctx.n_cols > 0 and len(ctx.cells) > 0
        covered = [[0] * ctx.n_cols for _ in range(ctx.n_rows)] if ok else []
        for cell in ctx.cells:
            r0, r1 = cell["rows"]
            c0, c1 = cell["columns"]
            if not (0 <= r0 < r1 <= ctx.n_rows and 0 <= c0 < c1 <= ctx.n_cols):
                ok = False
                continue
            for r in range(r0, r1):
                for c in range(c0, c1):
                    covered[r][c] += 1
        if ok and any(covered[r][c] != 1 for r in range(ctx.n_rows) for c in range(ctx.n_cols)):
            ok = False
        return GridCheckOutcome(self.name, ok, () if ok else ("tsr_topology_invalid",))


class MonotonicAxesCheck:
    name = "monotonic_axes"

    def evaluate(self, ctx: GridCheckContext) -> GridCheckOutcome:
        min_px = AXIS_MIN_SPACING_PT * (ctx.dpi / 72.0) - 1e-6
        ok = (
            len(ctx.x_axes) >= 2
            and len(ctx.y_axes) >= 2
            and all((b - a) >= min_px for a, b in zip(ctx.x_axes, ctx.x_axes[1:], strict=False))
            and all((b - a) >= min_px for a, b in zip(ctx.y_axes, ctx.y_axes[1:], strict=False))
            and len(ctx.x_mpt) == len(ctx.x_axes)
            and len(ctx.y_mpt) == len(ctx.y_axes)
            and all((b - a) >= 4000 for a, b in zip(ctx.x_mpt, ctx.x_mpt[1:], strict=False))
            and all((b - a) >= 4000 for a, b in zip(ctx.y_mpt, ctx.y_mpt[1:], strict=False))
        )
        return GridCheckOutcome(self.name, ok, () if ok else ("monotonic_axes_invalid",))


class SpanBalanceCheck:
    name = "span_balance"

    def evaluate(self, ctx: GridCheckContext) -> GridCheckOutcome:
        ok = True
        area_sum = 0
        for cell in ctx.cells:
            r0, r1 = cell["rows"]
            c0, c1 = cell["columns"]
            if cell["rowspan"] != (r1 - r0) or cell["colspan"] != (c1 - c0):
                ok = False
            area_sum += cell["rowspan"] * cell["colspan"]
        ok = ok and area_sum == ctx.n_rows * ctx.n_cols
        return GridCheckOutcome(self.name, ok, () if ok else ("span_balance_invalid",))


class TokenConservationCheck:
    name = "token_conservation"

    def evaluate(self, ctx: GridCheckContext) -> GridCheckOutcome:
        if not ctx.input_token_ids:
            return GridCheckOutcome(self.name, True)
        assigned: list[int | str] = []
        for cell in ctx.cells:
            assigned.extend(cell.get("token_ids", []))
        for gap in ctx.grid_doc.get("unassigned_gaps", []):
            assigned.append(gap["token_id"])
        ok = sorted(str(t) for t in ctx.input_token_ids) == sorted(str(t) for t in assigned)
        return GridCheckOutcome(self.name, ok, () if ok else ("token_conservation_violated",))


class UirAndEmptyInkCheck:
    name = "uir_check"

    def evaluate(self, ctx: GridCheckContext) -> GridCheckOutcome:
        if ctx.table_image is None:
            return GridCheckOutcome(self.name, True)
        gray = ctx.table_image if ctx.table_image.mode == "L" else ctx.table_image.convert("L")
        uir = _compute_global_uir(gray, ctx.x_axes, ctx.y_axes, ctx.token_boxes)
        violations: list[str] = []
        bundles: list[EvidenceBundle] = []
        ok = uir <= UIR_GLOBAL_MAX
        if not ok:
            violations.append("uir_exceeded")
        for cell in ctx.cells:
            if cell.get("state") != "empty":
                continue
            ink_ratio, max_cc = _max_cc_area_dark(gray, tuple(cell["box_px"]))
            if ink_ratio <= EMPTY_CELL_INK_MAX and max_cc < EMPTY_CELL_CC_MIN_PX:
                continue
            eff_dpi = max(300, min(400, int(ctx.dpi)))
            bx0, by0, bx1, by1 = (int(round(v)) for v in cell["box_px"])
            crop_box = (
                max(0, bx0),
                max(0, by0),
                min(gray.width, max(bx0 + 1, bx1)),
                min(gray.height, max(by0 + 1, by1)),
            )
            png, size, _ = crop_evidence_png(gray, crop_box, dpi=eff_dpi)
            bundle = EvidenceBundle.create(
                address=cell.get("address") or dict(ctx.address_base or {"page": 1, "layer": "tsr"}),
                png_bytes=png,
                image_size=size,
                dpi=eff_dpi,
                conflict_card={"kind": "uncovered_ink_ocr_miss", "ink_ratio": round(ink_ratio, 4), "max_cc_px": max_cc},
            )
            bundles.append(bundle)
            if ctx.mutate_empty_ink_to_gap:
                cell["state"] = "gap"
                cell["gap_code"] = "uncovered_ink_ocr_miss"
                cell["evidence_bundle_id"] = bundle.bundle_id
            else:
                ok = False
                violations.append(f"empty_cell_has_ink:{cell['cell_id']}")
        return GridCheckOutcome(self.name, ok, tuple(violations), tuple(bundles), uir=uir)


class FourStatesAddressCheck:
    name = "four_states"

    def evaluate(self, ctx: GridCheckContext) -> GridCheckOutcome:
        ok = True
        for cell in ctx.cells:
            st = cell.get("state")
            if st not in ("value", "empty", "absent", "gap"):
                ok = False
                continue
            dec = cell.get("decimal_value")
            if dec is not None:
                try:
                    if Decimal(dec) == 0 and st != "value":
                        ok = False
                except Exception:
                    ok = False
            if st == "gap" and not cell.get("gap_code"):
                ok = False
            if not is_valid_address_v1(cell.get("address")):
                ok = False
        return GridCheckOutcome(self.name, ok, () if ok else ("four_states_or_address_invalid",))


DEFAULT_GRID_CHECKS: tuple[GridInvariantCheck, ...] = (
    TilingInvariantCheck(),
    MonotonicAxesCheck(),
    SpanBalanceCheck(),
    TokenConservationCheck(),
    UirAndEmptyInkCheck(),
    FourStatesAddressCheck(),
)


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
    checks_pipeline: Sequence[GridInvariantCheck] = DEFAULT_GRID_CHECKS,
) -> VerificationReport:
    """Enforce all `tsr-grid/1` invariants via composable `GridInvariantCheck` plugins."""
    x_axes = grid_doc.get("x_axes_px", [])
    y_axes = grid_doc.get("y_axes_px", [])
    ctx = GridCheckContext(
        grid_doc=grid_doc,
        x_axes=x_axes,
        y_axes=y_axes,
        x_mpt=grid_doc.get("x_axes_mpt", []),
        y_mpt=grid_doc.get("y_axes_mpt", []),
        n_rows=max(0, len(y_axes) - 1),
        n_cols=max(0, len(x_axes) - 1),
        cells=grid_doc.get("cells", []),
        input_token_ids=input_token_ids,
        token_boxes=token_boxes,
        table_image=table_image,
        dpi=dpi,
        address_base=address_base,
        mutate_empty_ink_to_gap=mutate_empty_ink_to_gap,
    )
    checks: dict[str, bool] = {}
    violations: list[str] = []
    bundles: list[EvidenceBundle] = []
    uir = 0.0
    for check in checks_pipeline:
        outcome = check.evaluate(ctx)
        checks[outcome.name] = outcome.passed
        violations.extend(outcome.violations)
        bundles.extend(outcome.bundles)
        if outcome.name == "uir_check":
            uir = outcome.uir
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


__all__ = [
    "ADDRESS_V1_SCHEMA",
    "AXIS_MIN_SPACING_PT",
    "DARK_INK_THRESHOLD",
    "DEFAULT_GRID_CHECKS",
    "EMPTY_CELL_CC_MIN_PX",
    "EMPTY_CELL_INK_MAX",
    "TSR_GRID_SCHEMA",
    "UIR_GLOBAL_MAX",
    "FourStatesAddressCheck",
    "GridCheckContext",
    "GridCheckOutcome",
    "GridInvariantCheck",
    "MonotonicAxesCheck",
    "SpanBalanceCheck",
    "TilingInvariantCheck",
    "TokenConservationCheck",
    "UirAndEmptyInkCheck",
    "VerificationReport",
    "build_cell_address",
    "compute_grits_top",
    "is_valid_address_v1",
    "validate_tsr_grid_schema",
    "verify_tsr_grid",
]
