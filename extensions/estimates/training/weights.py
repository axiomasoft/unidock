"""Content-verified separate weights storage for the estimates D12 module (zero regex)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.extensions.weights_store import (
    DEFAULT_MANIFEST_FILE,
    DEFAULT_WEIGHTS_FILE,
    load_weights,
    save_weights,
)

WEIGHTS_FILE = DEFAULT_WEIGHTS_FILE
MANIFEST_FILE = DEFAULT_MANIFEST_FILE
WEIGHTS_SCHEMA = "estimates-weights/1"


def save_classifier_weights(
    weights_dir: Path | str,
    classifier_weights: Mapping[str, Any],
) -> dict[str, Any]:
    """Atomically writes classifier weights and SHA-256 manifest outside core OCR weights."""
    return save_weights(
        weights_dir,
        classifier_weights,
        module_family="estimates_domain",
        weights_file=WEIGHTS_FILE,
        manifest_file=MANIFEST_FILE,
        schema=WEIGHTS_SCHEMA,
    )


def load_classifier_weights(weights_dir: Path | str) -> dict[str, Any]:
    """Loads classifier weights only after verifying SHA-256 against `weights_manifest.json`."""
    return load_weights(
        weights_dir,
        weights_file=WEIGHTS_FILE,
        manifest_file=MANIFEST_FILE,
        expected_schema=WEIGHTS_SCHEMA,
        expected_family="estimates_domain",
    )
