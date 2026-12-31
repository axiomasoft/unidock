"""Public facade for the local OCR page observation pipeline and Unix socket server."""

from __future__ import annotations

import threading

from adapters.ocr.engines.registry import EngineRegistry, default_registry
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
    observe_page,
)
from adapters.ocr.service.page_pipeline import (
    minimal_region as _minimal_region,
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

_SERVICE_REGISTRY_LOCK = threading.Lock()
_SERVICE_REGISTRY: EngineRegistry | None = None


def default_service_registry() -> EngineRegistry:
    """Return the shared default EngineRegistry (avoids cold-reloading ONNX per page)."""
    global _SERVICE_REGISTRY
    if _SERVICE_REGISTRY is not None:
        return _SERVICE_REGISTRY
    with _SERVICE_REGISTRY_LOCK:
        if _SERVICE_REGISTRY is None:
            _SERVICE_REGISTRY = default_registry(eslav_enabled=True)
        return _SERVICE_REGISTRY


def observe(
    path,
    request,
    *,
    registry: EngineRegistry | None = None,
    model_bundle=None,
    registry_root=None,
    model_load_policy=None,
):
    """Observe one PDF page returning wire-encoded observation records."""
    eff_registry = registry if registry is not None else default_service_registry()
    return list(
        observe_page(
            path,
            request,
            registry=eff_registry,
            model_bundle=model_bundle,
            registry_root=registry_root,
            model_load_policy=model_load_policy,
        ).records
    )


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
    "default_service_registry",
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
