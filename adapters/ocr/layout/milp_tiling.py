"""Compatibility re-export shim for adapters.ocr.detection.milp.milp_tiling."""

from adapters.ocr.detection.milp.milp_tiling import (  # noqa: F401
    AXIS_MIN_SPACING_PT,
    DEFAULT_GAMMA_CONT,
    DEFAULT_TIME_LIMIT_S,
    NARROW_COL_MIN_FRACTION,
    NARROW_COL_MIN_PX,
    TOKEN_SLICE_REJECT_RATIO,
    FusionWeights,
    TilingResult,
    fuse_axes,
    score_grid_edges,
    solve_rectangular_tiling,
)
