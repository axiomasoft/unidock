"""Compatibility re-export shim for adapters.ocr.detection.milp.milp_solvers."""

from adapters.ocr.detection.milp.milp_solvers import (  # noqa: F401
    _full_edges,
    _rect_to_edges,
    _solve_dcel_fallback,
    _solve_highs_milp,
    _tiling_objective,
    extract_rectangles_from_edges,
)
