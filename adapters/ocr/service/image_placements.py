"""Structural image invocations from the sandboxed PDF reader in unrotated PDF space."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from adapters.ocr.geometry.affine import chain, corners, decimals, inverse, pt
from adapters.ocr.geometry.tiling import MAX_COORD_PT
from adapters.wire import require

MAX_PAGE_IMAGES = 4096


def _placement(hit: dict, unit: Decimal, previous: int) -> dict:
    obj = hit["object"]
    require(isinstance(obj, list) and len(obj) == 2 and all(type(n) is int for n in obj), "image_object")
    require(0 < obj[0] <= 0xFFFFFFFF and 0 <= obj[1] <= 65535, "image_object")
    width, height, ordinal = hit["width"], hit["height"], hit["ordinal"]
    require(all(type(n) is int and 0 < n <= 0x7FFFFFFF for n in (width, height, ordinal)), "image_size")
    require(ordinal > previous, "image_order")
    matrix = hit["ctm"]
    require(isinstance(matrix, list) and len(matrix) == 6 and all(type(x) in (int, float) for x in matrix), "ctm")
    ctm = tuple(Decimal(str(x)) for x in matrix)
    require(0 < unit <= 75000 and all(n.is_finite() and abs(n) <= MAX_COORD_PT for n in ctm), "coordinate")
    # Image sample rows run down from the top of the unit square. The CTM
    # already includes enclosing Form matrices. Display rotation is separate.
    forward = chain((Decimal(1) / width, 0, 0, -Decimal(1) / height, 0, 1), ctm, (unit, 0, 0, unit, 0, 0))
    polygon = [pt(forward, pair) for pair in corners((0, 0, width, height))]
    require(all(abs(n) <= MAX_COORD_PT for pair in polygon for n in pair), "coordinate")
    return dict(
        placement={"image": f"{obj[0]} {obj[1]}"},
        info={"width": width, "height": height},
        ordinal=ordinal,
        structural={
            "pdf_to_image": decimals(inverse(forward)),
            "pdf_mpt": [[round(n * 1000) for n in pair] for pair in polygon],
        },
    )


def attach_raster(meta: dict, request: Mapping[str, Any], gaps: list[str]) -> None:
    """Supply only verified invocations when the renderer has no placement metadata."""
    ops = request.get("operators")
    if meta.get("raster") or not isinstance(ops, dict):
        return
    for reason in ("image_placement_hidden", "image_placement_limit", "image_placement_unresolved"):
        if reason in (ops.get("gaps") or ()):
            gaps.append(reason)
    placements = ops.get("image_placements", [])
    require(isinstance(placements, list) and len(placements) <= MAX_PAGE_IMAGES, "image_placements")
    raster: list[dict] = []
    for hit in placements:
        try:
            unit = Decimal(str(meta["geometry"]["unit"]))
            raster.append(_placement(hit, unit, raster[-1]["ordinal"] if raster else 0))
        except (ValueError, KeyError, TypeError, ArithmeticError):
            if "image_placement_unresolved" not in gaps:
                gaps.append("image_placement_unresolved")
    meta["raster"] = raster
