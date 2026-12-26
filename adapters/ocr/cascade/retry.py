"""Thin compatibility shim re-exporting bounded cell retry from adapters.ocr.arbitration."""

from adapters.ocr.arbitration.cell_retry import (
    _inset_crop,
    _needs_symbol_probe,
    _resolve_symbol_reading,
    disputed,
    local,
    mapped,
)

__all__ = ["_inset_crop", "_needs_symbol_probe", "_resolve_symbol_reading", "disputed", "local", "mapped"]
