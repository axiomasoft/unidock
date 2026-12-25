"""Standalone estimates D12 extension package (outside unidock core)."""

from extensions.estimates.engine import (
    EstimateExtension,
    EstimateOcrPolicy,
    default_ocr_policy,
    stitch_estimate,
    tables_to_domain_document,
)
from extensions.estimates.normalization import canonical_unit_base, normalize_unit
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
    "default_ocr_policy",
    "export_training_dataset",
    "load_classifier_weights",
    "normalize_unit",
    "save_classifier_weights",
    "stitch_estimate",
    "tables_to_domain_document",
    "train_estimate_classifiers",
    "verify_estimate",
]
