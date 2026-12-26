"""Contracts bridging Compact Wire v3, Canonical Attached v2, and unidock estimate schemas."""

from extensions.estimates.contracts.manifest import (
    MANIFEST_MODES,
    ManifestWindow,
    PositionManifest,
    build_position_manifest,
)
from extensions.estimates.contracts.prompts import PROMPT_STEPS, load_prompt_bundle
from extensions.estimates.contracts.wire_v3 import (
    attached_v2_to_unidock,
    compact_v3_from_attached_v2,
    hydrate_compact_v3,
    normalize_composite_index_values,
    unidock_to_attached_v2,
)

__all__ = [
    "MANIFEST_MODES",
    "ManifestWindow",
    "PROMPT_STEPS",
    "PositionManifest",
    "attached_v2_to_unidock",
    "build_position_manifest",
    "compact_v3_from_attached_v2",
    "hydrate_compact_v3",
    "load_prompt_bundle",
    "normalize_composite_index_values",
    "unidock_to_attached_v2",
]
