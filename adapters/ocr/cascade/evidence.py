"""Compatibility shim re-exporting Blind-First EvidenceBundle from adapters.ocr.contracts."""

from adapters.ocr.contracts.evidence import (  # noqa: F401
    ALLOWED_PACKING_MODES,
    AnchorLeakError,
    EvidenceBundle,
    FORBIDDEN_KEYS,
    FORBIDDEN_NUMERIC_MODES,
    MASK_GRAY_HEX,
    MAX_EVIDENCE_DPI,
    MAX_EVIDENCE_PNG_BYTES,
    MIN_EVIDENCE_DPI,
    SOM_ALPHABET,
    _encode_png,
    assert_no_forbidden_keys,
    asymmetric_pad_box,
    crop_evidence_png,
    crop_evidence_with_border_check,
    detect_border_ink_contact,
    is_packing_mode_allowed,
    mask_numeric_boxes,
    pad_canvas_white,
    som_tag,
)
