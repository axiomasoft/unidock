"""12 independent complexity axes and stratified Latin Hypercube Sampling."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

AXIS_NAMES: tuple[str, ...] = (
    "format_family",
    "page_count_tier",
    "layout_topology",
    "table_span_complexity",
    "numeric_scale_precision",
    "tetrad_density",
    "author_error_rate",
    "pdf_adversarial_traps",
    "geometric_warp_severity",
    "scan_degradation",
    "office_traps",
    "container_encoding",
)

AXIS_DOMAINS: dict[str, tuple[Any, ...]] = {
    "format_family": (
        "pdf_vector",
        "pdf_scan",
        "pdf_mixed",
        "xlsx",
        "ods",
        "docx",
        "xml_structured",
        "container_zip",
    ),
    "page_count_tier": (1, 2, 3, 4, 6),
    "layout_topology": (
        "single_column",
        "two_column",
        "sidebar_stamp",
        "nested_header",
        "split_table",
    ),
    "table_span_complexity": (0, 1, 2, 3),
    "numeric_scale_precision": (
        "plain",
        "comma_nbsp",
        "negative_signed",
        "scale_k1000",
        "scale_m001",
    ),
    "tetrad_density": ("none", "sparse", "dense_all_four"),
    "author_error_rate": ("none", "single_product_error", "multi_row_error"),
    "pdf_adversarial_traps": (
        "none",
        "broken_tounicode",
        "invisible_tr3",
        "ocg_ocmd",
        "white_overlay",
        "form_xobject",
        "all_traps",
    ),
    "geometric_warp_severity": ("none", "mild", "moderate", "severe"),
    "scan_degradation": ("clean", "low_contrast", "speckle_jpeg", "bleed_stamp"),
    "office_traps": (
        "none",
        "stale_formula_cache",
        "ods_repeated_1024",
        "docx_track_changes",
    ),
    "container_encoding": (
        "plain_utf8",
        "nested_zip_dup",
        "inaccessible_branch",
        "mixed_nbsp_unicode",
    ),
}

NIGHTLY_PAGE_TIERS: tuple[int, ...] = (1, 8, 32, 120, 500)


@dataclass(frozen=True)
class AxisVector:
    format_family: str
    page_count_tier: int
    layout_topology: str
    table_span_complexity: int
    numeric_scale_precision: str
    tetrad_density: str
    author_error_rate: str
    pdf_adversarial_traps: str
    geometric_warp_severity: str
    scan_degradation: str
    office_traps: str
    container_encoding: str

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in AXIS_NAMES}


def latin_hypercube_sample(
    count: int,
    seed: int,
    *,
    profile: str = "ci_daily",
) -> list[AxisVector]:
    """Deterministic stratified Latin Hypercube Sampling over the 12 axes."""
    if count <= 0:
        raise ValueError("count must be positive")
    if profile not in ("ci_daily", "nightly_500p"):
        raise ValueError(f"unsupported profile: {profile}")

    rng = random.Random(seed)  # noqa: S311  # deterministic LHS seed, non-crypto
    columns: dict[str, list[Any]] = {}
    for axis_idx, name in enumerate(AXIS_NAMES):
        domain = NIGHTLY_PAGE_TIERS if (name == "page_count_tier" and profile == "nightly_500p") else AXIS_DOMAINS[name]
        axis_rng = random.Random(seed ^ ((axis_idx + 1) * 0x9E3779B1))  # noqa: S311  # deterministic LHS axis seed
        strata_perm = list(range(count))
        axis_rng.shuffle(strata_perm)
        values: list[Any] = []
        n_dom = len(domain)
        for s in strata_perm:
            # Map continuous stratified sample u in [s/count, (s+1)/count) onto domain index.
            u = (s + axis_rng.random()) / count
            dom_idx = min(n_dom - 1, int(u * n_dom))
            values.append(domain[dom_idx])
        columns[name] = values

    # Guarantee full domain coverage of format_family when count >= len(format_family).
    if count >= len(AXIS_DOMAINS["format_family"]):
        fam_domain = AXIS_DOMAINS["format_family"]
        present = set(columns["format_family"])
        missing = [f for f in fam_domain if f not in present]
        for idx, fam in enumerate(missing):
            columns["format_family"][idx] = fam

    rng.shuffle(columns["format_family"])
    return [AxisVector(**{name: columns[name][i] for name in AXIS_NAMES}) for i in range(count)]
