"""Standalone estimates D12 extension package (outside unidock core)."""

from extensions.estimates.engine import (
    EstimateExtension,
    EstimateOcrPolicy,
    default_ocr_policy,
    stitch_estimate,
    tables_to_domain_document,
)
from extensions.estimates.normalization import canonical_unit_base, normalize_unit
from extensions.estimates.parsers import (
    deduplicate_composite_walls,
    detect_ifc_engine,
    lookup_xsd_profile,
    parse_arps_1_10,
    parse_fns_xml,
    parse_gge_xml,
    parse_gsfx_bytes,
    verify_xsd_registry,
)
from extensions.estimates.training import (
    LinearMultiClassHead,
    export_training_dataset,
    load_classifier_weights,
    save_classifier_weights,
    train_estimate_classifiers,
)
from extensions.estimates.verification import VerificationDiagnostic, verify_estimate

__all__ = [
    "EstimateExtension",
    "EstimateOcrPolicy",
    "LinearMultiClassHead",
    "VerificationDiagnostic",
    "canonical_unit_base",
    "deduplicate_composite_walls",
    "default_ocr_policy",
    "detect_ifc_engine",
    "export_training_dataset",
    "load_classifier_weights",
    "lookup_xsd_profile",
    "normalize_unit",
    "parse_arps_1_10",
    "parse_fns_xml",
    "parse_gge_xml",
    "parse_gsfx_bytes",
    "save_classifier_weights",
    "stitch_estimate",
    "tables_to_domain_document",
    "train_estimate_classifiers",
    "verify_estimate",
    "verify_xsd_registry",
]
