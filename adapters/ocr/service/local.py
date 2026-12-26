"""Public facade for the local OCR page observation pipeline and Unix socket server."""

from __future__ import annotations

from adapters.ocr.service.local_table import (
    MAX_PAGE_ROWS,
    MAX_RECORD_BYTES,
    MAX_RESPONSE_BYTES,
    MAX_TABLE_CELLS,
    _interior_ink_pixels,
    fits,
    points,
    table,
)
from adapters.ocr.service.page_pipeline import (
    build_pdf_requests,
    crop_dims_mpt,
    minimal_region as _minimal_region,
    observe_page,
)
from adapters.ocr.service.socket_server import (
    DEFAULT_MAX_OCR_PAGES,
    FRAME,
    HARD_MAX_OCR_PAGES,
    LOCK,
    handle,
    max_ocr_pages,
    serve,
    verify,
)


def observe(path, request, *, registry=None):
    """Observe one PDF page returning wire-encoded observation records."""
    return list(observe_page(path, request, registry=registry).records)


__all__ = [
    "DEFAULT_MAX_OCR_PAGES",
    "FRAME",
    "HARD_MAX_OCR_PAGES",
    "LOCK",
    "MAX_PAGE_ROWS",
    "MAX_RECORD_BYTES",
    "MAX_RESPONSE_BYTES",
    "MAX_TABLE_CELLS",
    "_interior_ink_pixels",
    "_minimal_region",
    "build_pdf_requests",
    "crop_dims_mpt",
    "fits",
    "handle",
    "max_ocr_pages",
    "observe",
    "observe_page",
    "points",
    "serve",
    "table",
    "verify",
]
