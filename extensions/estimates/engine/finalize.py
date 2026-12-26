"""Post-extraction stitching, verification, and diagnostics application for estimates."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from extensions.estimates.contracts.manifest import build_position_manifest
from extensions.estimates.engine.stitcher import stitch_estimate
from extensions.estimates.verification import VerificationDiagnostic, verify_estimate


def finalize_estimates(
    estimates: list[dict[str, Any]],
    est_extra_diags: Sequence[Sequence[VerificationDiagnostic]],
    est_flags: Sequence[Sequence[bool]],
    *,
    weights: Mapping[str, Any],
    verif_policy: Mapping[str, Any] | None,
    unit_aliases: Mapping[str, Sequence[str]] | None,
    gaps: list[dict[str, Any]],
    raw_indices: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Run stitching (for non-raw estimates) and 4-level Decimal verification."""
    conflicts: list[dict[str, Any]] = []
    skip_stitch = raw_indices or set()
    for idx, est in enumerate(estimates):
        if idx not in skip_stitch:
            stitch_estimate(est, weights=weights)
        for g in est["gaps"]:
            if g.get("reason") == "orphan_numbers_unmatched":
                gaps.append(g)
        v_res = verify_estimate(
            est,
            policy=verif_policy,
            canonical_unit_aliases=unit_aliases,
            extra_diagnostics=est_extra_diags[idx],
            has_usn_marker=est_flags[idx][0],
            has_vat_exempt_marker=est_flags[idx][1],
        )
        est["validation_status"] = v_res["validation_status"]
        est["validation_notes"] = v_res["validation_notes"]
        row_diags: dict[int, list[dict[str, Any]]] = {}
        for note in v_res["validation_notes"]:
            ridx = note.get("row_index")
            if isinstance(ridx, int):
                row_diags.setdefault(ridx, []).append(note)
        for it in est["items"]:
            notes_for_row = row_diags.get(it["row_index"])
            it["quality"] = (
                {
                    "validator": {
                        "reasons": [n["code"] for n in notes_for_row],
                        "notes": [n["message"] for n in notes_for_row],
                    }
                }
                if notes_for_row
                else None
            )
        has_unresolved_loss = any(g.get("reason") == "unresolved_table_header" for g in est["gaps"])
        if est["rows_extracted"] == 0 and (
            has_unresolved_loss or (est["rows_expected"] is not None and est["rows_expected"] > 0)
        ):
            est["validation_status"] = "invalid"
        if v_res["total_amount"] is not None:
            est["total_amount"] = v_res["total_amount"]
        if v_res["tax_regime"] is not None:
            est["tax_regime"] = v_res["tax_regime"]
        if v_res["tax_rate"] is not None:
            est["tax_rate"] = v_res["tax_rate"]
            est["passport"]["vat_rate"] = v_res["tax_rate"]
        for sec in est["sections"]:
            sec_id = sec["section_id"]
            if sec_id in v_res["section_computed"]:
                sec["computed_subtotal"] = v_res["section_computed"][sec_id]
        est["position_manifest"] = build_position_manifest(est).to_dict()
        conflicts.extend(v_res["conflicts"])
    return conflicts
