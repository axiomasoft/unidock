"""Channel C neural TSR (`TATR-v1.1-All` strip tiling, `LORE` curved fallback), layout split & archetypes."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from adapters.common.onnx_factory import verify_sha256sums_manifest
from adapters.ocr.engines.manifest_onnx import ManifestOnnxRuntime

ROOT = Path(__file__).resolve().parents[3]
TSR_ENGINES_DIR = ROOT / "engines/tsr"
TATR_STRIP_TRIGGER_ROWS = 35
TATR_STRIP_ROWS = 22
TATR_STRIP_OVERLAP_ROWS = 5
XY_CUT_GAP_FACTOR = 2.0


@dataclass(frozen=True)
class RowStrip:
    strip_index: int
    start_row: int
    end_row: int
    header_rows: int
    crop_box: tuple[float, float, float, float]
    global_row_indices: tuple[int, ...]
    local_to_global_y: tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class TsrChannelResult:
    model_id: str
    status: str
    x_axes: tuple[float, ...]
    y_axes: tuple[float, ...]
    h_probs: tuple[tuple[float, ...], ...]
    v_probs: tuple[tuple[float, ...], ...]
    tiled_strips: int
    gap: str | None = None


@dataclass(frozen=True)
class ArchetypeConfig:
    """Caller-supplied geometric parameters for neutral table archetype tagging."""

    corner_block_specs_mm: tuple[tuple[float, float], ...] = ()
    size_tolerance: float = 0.04
    kv_max_cols: int = 3
    kv_max_rows: int = 12
    min_data_rows: int = 3
    min_data_cols: int = 3
    xy_gap_factor: float = XY_CUT_GAP_FACTOR


def verify_tsr_manifests(base_dir: Path = TSR_ENGINES_DIR) -> dict[str, str]:
    """Verify `engines/tsr/SHA256SUMS` against manifest files on disk."""
    return verify_sha256sums_manifest(base_dir)


class TsrOnnxRuntime:
    """Fail-closed offline wrapper around pinned TSR/layout ONNX manifests."""

    def __init__(
        self,
        *,
        base_dir: Path = TSR_ENGINES_DIR,
        weights_dir: Path | None = None,
        ort_module: Any | None = None,
        use_gpu: bool = False,
    ) -> None:
        self._runtime = ManifestOnnxRuntime(
            base_dir=base_dir,
            weights_dir=weights_dir,
            ort_module=ort_module,
            use_gpu=use_gpu,
            gap_prefix="tsr",
        )
        self.base_dir = self._runtime.base_dir
        self.weights_dir = self._runtime.weights_dir
        self.ort_module = ort_module
        self.use_gpu = use_gpu
        self.verified_manifests = self._runtime.verified_manifests
        self.manifest = self._runtime.manifest

    def list_models(self) -> tuple[str, ...]:
        return self._runtime.list_models()

    def model_spec(self, model_id: str) -> dict[str, Any]:
        return self._runtime.model_spec(model_id)

    def create_session(self, model_id: str) -> tuple[str, Any | None, str | None]:
        return self._runtime.create_session(model_id)


def plan_row_strips(
    table_box: Sequence[float],
    row_bounds: Sequence[tuple[float, float]],
    *,
    trigger_rows: int = TATR_STRIP_TRIGGER_ROWS,
    strip_rows: int = TATR_STRIP_ROWS,
    overlap_rows: int = TATR_STRIP_OVERLAP_ROWS,
    header_rows: int = 2,
) -> list[RowStrip]:
    """Plan overlapping horizontal strips for dense tables (`R > 35`), prepending header bands."""
    x0, y0, x1, y1 = (float(v) for v in table_box)
    n_rows = len(row_bounds)
    if n_rows <= trigger_rows or strip_rows <= overlap_rows:
        mapping = tuple((y_lo - y0, y_lo) for y_lo, _ in row_bounds)
        return [RowStrip(0, 0, n_rows, 0, (x0, y0, x1, y1), tuple(range(n_rows)), mapping)]

    hdr = max(0, min(header_rows, n_rows // 4))
    step = max(1, strip_rows - overlap_rows)
    strips: list[RowStrip] = []
    start = 0
    idx = 0
    while start < n_rows:
        end = min(n_rows, start + strip_rows)
        if end == n_rows and idx > 0 and end - start <= overlap_rows:
            break
        sy0 = row_bounds[start][0]
        sy1 = row_bounds[end - 1][1]
        if start == 0 or hdr == 0:
            global_idx = tuple(range(start, end))
            mapping = tuple((row_bounds[r][0] - sy0, row_bounds[r][0]) for r in global_idx)
        else:
            hdr_h = max(0.0, row_bounds[hdr - 1][1] - row_bounds[0][0])
            hdr_idx = list(range(hdr))
            body_idx = [r for r in range(start, end) if r >= hdr]
            global_idx = tuple(hdr_idx + body_idx)
            mapping = tuple(
                [(row_bounds[r][0] - row_bounds[0][0], row_bounds[r][0]) for r in hdr_idx]
                + [(hdr_h + (row_bounds[r][0] - sy0), row_bounds[r][0]) for r in body_idx]
            )
        strips.append(RowStrip(idx, start, end, hdr if start > 0 else 0, (x0, sy0, x1, sy1), global_idx, mapping))
        if end >= n_rows:
            break
        start += step
        idx += 1
    return strips


def _dedup_axes(values: Sequence[float], tol: float = 4.0) -> tuple[float, ...]:
    if not values:
        return ()
    ordered = sorted(float(v) for v in values)
    groups: list[list[float]] = [[ordered[0]]]
    for v in ordered[1:]:
        if v - groups[-1][-1] <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    return tuple(sum(g) / len(g) for g in groups)


def run_tatr_striped(
    runtime: TsrOnnxRuntime,
    image: Image.Image | None,
    table_box: Sequence[float],
    row_bounds: Sequence[tuple[float, float]] = (),
    *,
    curved: bool = False,
    header_rows: int = 2,
    runner: Callable[[Image.Image | None, RowStrip, str], dict[str, Any]] | None = None,
) -> TsrChannelResult:
    """Run O(R+C) `TATR-v1.1-All` (with strip tiling when R > 35) or `LORE` fallback for curved tables."""
    model_id = "lore" if curved else "tatr_v1_1_all"
    strips = plan_row_strips(table_box, row_bounds, header_rows=header_rows)
    if runner is None:
        status, session, gap = runtime.create_session(model_id)
        if status != "OK" or session is None:
            return TsrChannelResult(model_id, status, (), (), (), (), len(strips), gap)
        return TsrChannelResult(model_id, "POSTPROCESS_MISSING", (), (), (), (), len(strips), "tsr_postprocess_missing")

    all_x: list[float] = []
    all_y: list[float] = []
    h_prob_acc: list[tuple[float, ...]] = []
    v_prob_acc: list[tuple[float, ...]] = []
    for strip in strips:
        crop = None
        if image is not None:
            cx0, cy0, cx1, cy1 = (round(v) for v in strip.crop_box)
            cx0, cy0 = max(0, cx0), max(0, cy0)
            cx1, cy1 = min(image.width, cx1), min(image.height, cy1)
            crop = image.crop((cx0, cy0, cx1, cy1)) if cx1 > cx0 and cy1 > cy0 else None
        out = runner(crop, strip, model_id)
        all_x.extend(float(x) for x in out.get("x_axes", ()))
        all_y.extend(float(y) for y in out.get("y_axes", ()))
        if out.get("h_probs"):
            h_prob_acc.extend(tuple(float(p) for p in r) for r in out["h_probs"])
        if out.get("v_probs"):
            v_prob_acc.extend(tuple(float(p) for p in r) for r in out["v_probs"])

    return TsrChannelResult(
        model_id=model_id,
        status="OK",
        x_axes=_dedup_axes(all_x, tol=4.0),
        y_axes=_dedup_axes(all_y, tol=4.0),
        h_probs=tuple(h_prob_acc),
        v_probs=tuple(v_prob_acc),
        tiled_strips=len(strips),
        gap=None,
    )


def _median_token_height(tokens: Sequence[Any]) -> float:
    heights = [
        float(b[3]) - float(b[1])
        for t in tokens
        if (b := (t.box if hasattr(t, "box") else t[1])) and (float(b[3]) - float(b[1])) > 0
    ]
    if not heights:
        return 12.0
    heights.sort()
    return heights[len(heights) // 2]


def _merge_intervals(intervals: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [list(ordered[0])]
    for lo, hi in ordered[1:]:
        if lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    return [(a, b) for a, b in merged]


def split_merged_tables(
    table_box: Sequence[float],
    segments: Sequence[Any],
    tokens: Sequence[Any],
    *,
    gap_factor: float = XY_CUT_GAP_FACTOR,
    max_depth: int = 4,
) -> list[tuple[float, float, float, float]]:
    """Split merged tables via XY-Cut++ gaps >= `gap_factor * median_row_height`."""
    x0, y0, x1, y1 = (float(v) for v in table_box)
    if max_depth <= 0 or (x1 - x0) < 20.0 or (y1 - y0) < 20.0:
        return [(x0, y0, x1, y1)]
    inner_toks = [
        t
        for t in tokens
        if (b := (t.box if hasattr(t, "box") else t[1])) and b[2] > x0 and b[0] < x1 and b[3] > y0 and b[1] < y1
    ]
    if len(inner_toks) < 2:
        return [(x0, y0, x1, y1)]
    min_gap = max(8.0, gap_factor * _median_token_height(inner_toks))

    for axis in ("y", "x"):
        spans: list[tuple[float, float]] = [
            (float(b[1]), float(b[3])) if axis == "y" else (float(b[0]), float(b[2]))
            for t in inner_toks
            if (b := (t.box if hasattr(t, "box") else t[1]))
        ]
        for s in segments:
            if axis == "y" and s.orientation == "H" and s.x1 > x0 and s.x0 < x1:
                spans.append((s.y0 - 2.0, s.y1 + 2.0))
            elif axis == "x" and s.orientation == "V" and s.y1 > y0 and s.y0 < y1:
                spans.append((s.x0 - 2.0, s.x1 + 2.0))
        merged = _merge_intervals(spans)
        best_gap = (0.0, 0.0)
        for (_, a_hi), (b_lo, _) in zip(merged, merged[1:], strict=False):
            gap = b_lo - a_hi
            if gap >= min_gap and gap > (best_gap[1] - best_gap[0]):
                best_gap = (a_hi, b_lo)
        if best_gap[1] - best_gap[0] >= min_gap:
            cut = 0.5 * (best_gap[0] + best_gap[1])
            if axis == "y":
                return split_merged_tables(
                    (x0, y0, x1, cut), segments, inner_toks, gap_factor=gap_factor, max_depth=max_depth - 1
                ) + split_merged_tables(
                    (x0, cut, x1, y1), segments, inner_toks, gap_factor=gap_factor, max_depth=max_depth - 1
                )
            return split_merged_tables(
                (x0, y0, cut, y1), segments, inner_toks, gap_factor=gap_factor, max_depth=max_depth - 1
            ) + split_merged_tables(
                (cut, y0, x1, y1), segments, inner_toks, gap_factor=gap_factor, max_depth=max_depth - 1
            )
    return [(x0, y0, x1, y1)]


_DEFAULT_ARCHETYPE_CONFIG = ArchetypeConfig()


def classify_archetype(
    box_px: Sequence[float],
    page_size_px: Sequence[float],
    *,
    dpi: int = 300,
    rows: int = 0,
    cols: int = 0,
    token_density: float = 0.0,
    has_border: bool = True,
    is_bottom_zone: bool = False,
    config: ArchetypeConfig = _DEFAULT_ARCHETYPE_CONFIG,
) -> str:
    """Tag a table region using caller-supplied geometric parameters (zero hardcoded standards)."""
    x0, y0, x1, y1 = (float(v) for v in box_px)
    pw, ph = (float(v) for v in page_size_px)
    px_to_mm = 25.4 / max(float(dpi), 1.0)
    w_mm = (x1 - x0) * px_to_mm
    h_mm = (y1 - y0) * px_to_mm

    in_bottom_right = x1 >= 0.72 * pw and y1 >= 0.72 * ph
    if in_bottom_right and config.corner_block_specs_mm:
        tol = config.size_tolerance
        for spec_w, spec_h in config.corner_block_specs_mm:
            if abs(w_mm - spec_w) <= spec_w * tol and abs(h_mm - spec_h) <= spec_h * tol:
                return "corner_title_block"

    if is_bottom_zone and not has_border and rows <= 6 and token_density < 0.25:
        return "signature_block"
    if (
        has_border
        and 1 <= cols <= config.kv_max_cols
        and 1 <= rows <= config.kv_max_rows
        and rows < config.min_data_rows
    ):
        return "boxed_metadata_kv"
    if has_border and 2 <= cols <= config.kv_max_cols and rows <= config.kv_max_rows and token_density < 0.4:
        return "boxed_metadata_kv"
    if rows >= config.min_data_rows and cols >= config.min_data_cols:
        return "data_grid"
    return "auxiliary_table"


__all__ = [
    "ROOT",
    "TATR_STRIP_OVERLAP_ROWS",
    "TATR_STRIP_ROWS",
    "TATR_STRIP_TRIGGER_ROWS",
    "TSR_ENGINES_DIR",
    "XY_CUT_GAP_FACTOR",
    "ArchetypeConfig",
    "RowStrip",
    "TsrChannelResult",
    "TsrOnnxRuntime",
    "classify_archetype",
    "plan_row_strips",
    "run_tatr_striped",
    "split_merged_tables",
    "verify_tsr_manifests",
]
