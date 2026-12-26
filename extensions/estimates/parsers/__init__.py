"""Versioned industry estimate parsers strictly inside `extensions/estimates/`."""

from extensions.estimates.parsers.arps import ARPS_SIGNATURE, ParsedArps, parse_arps_1_10
from extensions.estimates.parsers.dispatcher import (
    RawDispatchResult,
    RawEstimateDispatcher,
    RawParserEntry,
    default_raw_dispatcher,
)
from extensions.estimates.parsers.fns import ParsedFnsDocument, parse_fns_xml
from extensions.estimates.parsers.gge import (
    GGE_FAMILY_REGISTRY,
    GgeFamilySpec,
    ParsedGgeDocument,
    parse_gge_xml,
)
from extensions.estimates.parsers.gge_summary import (
    SummaryNode,
    SummaryTree,
    build_gge_summary_tree,
)
from extensions.estimates.parsers.gsfx import GSFX_DOC_TYPE_GUID, ParsedGsfx, parse_gsfx_bytes
from extensions.estimates.parsers.ifc_contract import (
    IfcEngineStatus,
    deduplicate_composite_walls,
    detect_ifc_engine,
)
from extensions.estimates.parsers.xml_common import (
    DEFAULT_CYRILLIC_HOMOGLYPH_POLICY,
    FourStateDecimal,
    HomoglyphPolicy,
    normalize_xml_tag_homoglyphs,
    parse_four_state_decimal,
)
from extensions.estimates.parsers.xsd_registry import lookup_xsd_profile, verify_xsd_registry

__all__ = [
    "ARPS_SIGNATURE",
    "DEFAULT_CYRILLIC_HOMOGLYPH_POLICY",
    "GGE_FAMILY_REGISTRY",
    "GSFX_DOC_TYPE_GUID",
    "FourStateDecimal",
    "GgeFamilySpec",
    "HomoglyphPolicy",
    "IfcEngineStatus",
    "ParsedArps",
    "ParsedFnsDocument",
    "ParsedGgeDocument",
    "ParsedGsfx",
    "RawDispatchResult",
    "RawEstimateDispatcher",
    "RawParserEntry",
    "SummaryNode",
    "SummaryTree",
    "build_gge_summary_tree",
    "deduplicate_composite_walls",
    "default_raw_dispatcher",
    "detect_ifc_engine",
    "lookup_xsd_profile",
    "normalize_xml_tag_homoglyphs",
    "parse_arps_1_10",
    "parse_fns_xml",
    "parse_four_state_decimal",
    "parse_gge_xml",
    "parse_gsfx_bytes",
    "verify_xsd_registry",
]
