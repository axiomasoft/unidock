"""Pass-2 volume-level orientation consensus helpers."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.ocr.assembly.config import AssemblyPolicy

VALID_QUADRANTS = frozenset({0, 90, 180, 270})
_DEFAULT_ASSEMBLY_POLICY = AssemblyPolicy()


def compute_volume_consensus(
    votes: Sequence[int | None],
    *,
    policy: AssemblyPolicy = _DEFAULT_ASSEMBLY_POLICY,
) -> int | None:
    """Return dominant side-rotated quadrant (90/270) when votes meet consensus ratio."""
    clean = [int(cw) % 360 for cw in votes if cw in VALID_QUADRANTS]
    if not clean:
        return None
    maj_cw, maj_cnt = Counter(clean).most_common(1)[0]
    if maj_cw in (90, 270) and maj_cnt >= policy.consensus_majority_ratio * len(clean):
        return maj_cw
    return None


def should_reobserve_page(
    page_blocks: Sequence[Mapping[str, Any]],
    corr_cw: int | None,
    majority_cw: int | None,
) -> bool:
    """Return True when a page disagrees with volume consensus and looks ambiguous or tableless."""
    if majority_cw is None or corr_cw == majority_cw:
        return False
    has_gap = any(b.get("text") == "gap:orientation_ambiguous" for b in page_blocks)
    has_tbl = any(b.get("role") == "table" for b in page_blocks)
    return corr_cw is None or has_gap or not has_tbl


__all__ = ["VALID_QUADRANTS", "compute_volume_consensus", "should_reobserve_page"]
