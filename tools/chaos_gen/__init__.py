"""Domain-neutral parametric synthetic chaos generator (Single-Source Dual Emitter)."""

from tools.chaos_gen.axes import AXIS_DOMAINS, AXIS_NAMES, AxisVector, latin_hypercube_sample
from tools.chaos_gen.emitters_office import (
    emit_container_zip_bytes,
    emit_docx_bytes,
    emit_ods_bytes,
    emit_xlsx_bytes,
    emit_xml_bytes,
    probe_office_backends,
)
from tools.chaos_gen.emitters_pdf import emit_pdf_bytes, probe_pdf_backends, summarize_pdf_structure
from tools.chaos_gen.generator import ChaosArtifact, SingleSourceChaosGenerator
from tools.chaos_gen.ir import (
    BlockIR,
    CellIR,
    ContentProfile,
    DocIR,
    GlobalModifier,
    PageIR,
    TableIR,
    derive_doc_key,
    emit_reference_snapshot,
)
from tools.chaos_gen.warp import (
    MAX_INVERSE_WARP_ERROR_PT,
    WarpParams,
    forward_warp_pt,
    inverse_warp_pt,
    verify_inverse_warp_error,
    warp_params_for_severity,
    warp_rect_to_polygon_mpt,
)

__all__ = [
    "AXIS_DOMAINS",
    "AXIS_NAMES",
    "AxisVector",
    "BlockIR",
    "CellIR",
    "ChaosArtifact",
    "ContentProfile",
    "DocIR",
    "GlobalModifier",
    "MAX_INVERSE_WARP_ERROR_PT",
    "PageIR",
    "SingleSourceChaosGenerator",
    "TableIR",
    "WarpParams",
    "derive_doc_key",
    "emit_container_zip_bytes",
    "emit_docx_bytes",
    "emit_ods_bytes",
    "emit_pdf_bytes",
    "emit_reference_snapshot",
    "emit_xlsx_bytes",
    "emit_xml_bytes",
    "forward_warp_pt",
    "inverse_warp_pt",
    "latin_hypercube_sample",
    "probe_office_backends",
    "probe_pdf_backends",
    "summarize_pdf_structure",
    "verify_inverse_warp_error",
    "warp_params_for_severity",
    "warp_rect_to_polygon_mpt",
]
