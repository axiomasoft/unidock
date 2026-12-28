"""Silver -> Gold reference-snapshot/1 pipeline with Pure Double-Blind Gold Core & decoy audits.

1. Pure Double-Blind Gold Core (25-30% of pool, min 60 families): 2 independent annotators
   with zero VLM hints and no timer, stratified page sampling (pi_{g,p}) for 500-page PDFs,
   blind 3rd expert arbitration on disagreements.
2. Cross-family silver draft (70-75%): VLM_A != VLM_L3 or deterministic_ensemble.
3. Hidden decoy injection (5-10%): decoy_catch_rate < 95% rejects entire annotator batch.
4. Decimal arithmetic critic (preserving author_error_in_source=True) + set_IoU/IoNew audit.
"""

from __future__ import annotations

import copy
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal
from typing import Any

from adapters.common.alignment import io_new, set_iou
from adapters.common.numeric import parse_decimal_strict
from tools.eval.silver_providers import (
    AgentDraftProvider,
    AgyNeonDraftProvider,
    Arbiter,
    VisionDraftProvider,
)
from tools.eval.snapshots import validate_snapshot

_DECOY_KINDS = ("decimal_shift", "sign_loss", "silent_swap", "dropped_modifier")

__all__ = [
    "AgentDraftProvider",
    "AgyNeonDraftProvider",
    "Arbiter",
    "BlindAnnotationRecord",
    "SilverToGoldPipeline",
    "VisionDraftProvider",
]


@dataclass(frozen=True)
class BlindAnnotationRecord:
    family_id: str
    annotator_a: str
    annotator_b: str
    vlm_hints_used: bool
    timer_disabled: bool
    disagreed: bool
    arbitrator_c: str | None
    resolved_payload: dict[str, Any]
    status: str = "gold_verified"


def build_blind_gold_record(
    *,
    family_id: str,
    annotator_a: str,
    annotator_b: str,
    payload_a: Mapping[str, Any],
    payload_b: Mapping[str, Any],
    vlm_hints_used: bool = False,
    timer_disabled: bool = True,
    arbitrator_c: str | None = None,
    arbitrated_payload: Mapping[str, Any] | None = None,
) -> BlindAnnotationRecord:
    """Validate Pure Double-Blind Gold Core protocol rules (fail-closed)."""
    a_id = annotator_a.strip()
    b_id = annotator_b.strip()
    if not a_id or not b_id or a_id == b_id:
        raise ValueError("double_blind_requires_two_distinct_annotators")
    if vlm_hints_used:
        raise ValueError("vlm_hints_forbidden_in_blind_gold_core")
    if not timer_disabled:
        raise ValueError("timer_must_be_disabled_in_blind_gold_core")

    disagreed = dict(payload_a) != dict(payload_b)
    if disagreed:
        c_id = (arbitrator_c or "").strip()
        if not c_id or c_id in (a_id, b_id) or arbitrated_payload is None:
            raise ValueError("disagreement_requires_blind_third_expert_arbitrator")
        resolved = copy.deepcopy(dict(arbitrated_payload))
    else:
        c_id = None
        resolved = copy.deepcopy(dict(payload_a))

    return BlindAnnotationRecord(
        family_id=family_id,
        annotator_a=a_id,
        annotator_b=b_id,
        vlm_hints_used=False,
        timer_disabled=True,
        disagreed=disagreed,
        arbitrator_c=c_id,
        resolved_payload=resolved,
    )


def stratified_page_sample(
    total_pages: int,
    budget: int,
    *,
    seed: int = 20261224,
    page_strata: Mapping[int, str] | None = None,
) -> list[dict[str, Any]]:
    """Stratified page sampling for multi-hundred-page PDFs with exact inclusion probability pi_{g,p}."""
    if total_pages <= 0 or budget <= 0:
        raise ValueError("total_pages and budget must be positive")
    eff_budget = min(total_pages, budget)
    rng = random.Random(seed)  # noqa: S311  # deterministic sampling seed, non-crypto

    groups: dict[str, list[int]] = {}
    for pno in range(1, total_pages + 1):
        if page_strata and pno in page_strata:
            label = str(page_strata[pno])
        elif pno <= 2:
            label = "front"
        elif pno >= total_pages - 1:
            label = "tail"
        else:
            label = "body"
        groups.setdefault(label, []).append(pno)

    # Guarantee at least 1 page per stratum when budget allows.
    alloc: dict[str, int] = {k: 0 for k in groups}
    if eff_budget >= len(groups):
        for k in sorted(groups):
            alloc[k] = 1
        left = eff_budget - len(groups)
    else:
        left = eff_budget

    while left > 0:
        candidates = [k for k in sorted(groups) if alloc[k] < len(groups[k])]
        if not candidates:
            break
        candidates.sort(key=lambda k: (-(len(groups[k]) - alloc[k]), k))
        alloc[candidates[0]] += 1
        left -= 1

    sampled: list[dict[str, Any]] = []
    for k in sorted(groups):
        pages = list(groups[k])
        n_g = alloc[k]
        if n_g == 0:
            continue
        pi_gp = n_g / len(pages)
        chosen = sorted(rng.sample(pages, n_g))
        for pno in chosen:
            sampled.append({"page": pno, "stratum": k, "inclusion_prob": round(pi_gp, 6)})
    sampled.sort(key=lambda r: r["page"])
    return sampled


def validate_cross_family_silver(
    silver_model_family: str | None,
    l3_model_family: str | None,
    *,
    generator_mode: str = "vlm",
) -> None:
    """Enforce VLM_A != VLM_L3 unless using deterministic_ensemble."""
    if generator_mode == "deterministic_ensemble":
        return
    if not silver_model_family or not l3_model_family:
        return
    if silver_model_family.strip().casefold() == l3_model_family.strip().casefold():
        raise ValueError(f"cross_family_silver_violation:{silver_model_family}=={l3_model_family}")


def inject_decoys(
    tasks: Sequence[Mapping[str, Any]],
    *,
    fraction: float = 0.08,
    seed: int = 20261224,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Inject 5-10% hidden corrupted decoy tasks into annotator batch."""
    if not (0.05 <= fraction <= 0.10):
        raise ValueError(f"decoy_fraction_out_of_range:{fraction}:expected_[0.05,0.10]")
    if not tasks:
        return [], set()

    rng = random.Random(seed)  # noqa: S311  # deterministic sampling seed, non-crypto
    n_decoys = max(1, int(round(len(tasks) * fraction)))
    out = [copy.deepcopy(dict(t)) for t in tasks]
    decoy_ids: set[str] = set()
    for idx in range(n_decoys):
        src = copy.deepcopy(dict(tasks[rng.randrange(len(tasks))]))
        kind = _DECOY_KINDS[idx % len(_DECOY_KINDS)]
        decoy_id = f"decoy_{idx:03d}_{kind}"
        src["task_id"] = decoy_id
        src["is_decoy"] = True
        src["decoy_kind"] = kind
        decoy_ids.add(decoy_id)
        pos = rng.randrange(len(out) + 1)
        out.insert(pos, src)
    return out, decoy_ids


def audit_annotator_decoys(
    annotator_id: str,
    decoy_ids: set[str] | Sequence[str],
    flagged_ids: set[str] | Sequence[str],
    *,
    min_catch_rate: float = 0.95,
) -> dict[str, Any]:
    """Reject entire annotator batch if decoy_catch_rate < 95%."""
    decoys = set(decoy_ids)
    flagged = set(flagged_ids)
    if not decoys:
        raise ValueError("decoy_ids must not be empty")
    caught = len(decoys & flagged)
    rate = caught / len(decoys)
    rejected = rate < min_catch_rate
    return {
        "annotator_id": annotator_id,
        "decoys_total": len(decoys),
        "decoys_caught": caught,
        "decoy_catch_rate": round(rate, 6),
        "min_catch_rate": min_catch_rate,
        "batch_rejected": rejected,
        "reason": "decoy_catch_rate_below_0_95" if rejected else "ok",
    }


def audit_pool_composition(
    blind_gold_families: Sequence[str],
    silver_families: Sequence[str],
    *,
    min_blind_fraction: float = 0.25,
    max_blind_fraction: float = 0.30,
    min_blind_families: int = 60,
    decoy_audits: Sequence[Mapping[str, Any]] = (),
    dev_families: Sequence[str] = (),
) -> dict[str, Any]:
    """Verify Pure Double-Blind Gold Core share, cross-cohort isolation, and decoy audits."""
    blind = set(blind_gold_families)
    silver = set(silver_families)
    dev = set(dev_families)
    total = len(blind) + len(silver)
    errors: list[str] = []

    if blind & silver:
        errors.append(f"blind_silver_overlap:{sorted(blind & silver)}")
    if (blind | silver) & dev:
        errors.append(f"dev_cohort_leak:{sorted((blind | silver) & dev)}")
    if len(blind) < min_blind_families:
        errors.append(f"blind_gold_below_min:{len(blind)}<{min_blind_families}")
    frac = (len(blind) / total) if total > 0 else 0.0
    if not (min_blind_fraction <= frac <= max_blind_fraction):
        errors.append(f"blind_gold_fraction_out_of_range:{round(frac, 4)}")
    rejected_batches = [str(a.get("annotator_id")) for a in decoy_audits if a.get("batch_rejected")]
    if rejected_batches:
        errors.append(f"rejected_annotator_batches:{rejected_batches}")

    return {
        "ok": not errors,
        "blind_gold_families": len(blind),
        "silver_families": len(silver),
        "total_families": total,
        "blind_gold_fraction": round(frac, 6),
        "rejected_annotator_batches": rejected_batches,
        "errors": errors,
    }


def _parse_decimal(text: str) -> Decimal | None:
    return parse_decimal_strict(text, reject_ambiguous_three_digit=False)


def _product_matches(a: Decimal, b: Decimal, expected: Decimal) -> bool:
    prod = a * b
    if prod == expected:
        return True
    exp_digits = expected.as_tuple().exponent
    if isinstance(exp_digits, int) and exp_digits <= 0:
        quantum = Decimal(1).scaleb(exp_digits)
        return (
            prod.quantize(quantum, rounding=ROUND_HALF_UP) == expected
            or prod.quantize(quantum, rounding=ROUND_HALF_EVEN) == expected
        )
    return False


def audit_table_decimals(pages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Check explicit qty * price == total or sum checks, honoring author_error_in_source."""
    issues: list[dict[str, Any]] = []
    for page in pages:
        for block in page.get("blocks", []):
            for chk in block.get("numeric_checks", []):
                if chk.get("author_error_in_source") is True:
                    # Source-authored discrepancies must be preserved faithfully, never rewritten.
                    continue
                kind = chk.get("kind")
                if kind == "product":
                    a = _parse_decimal(str(chk.get("a", "")))
                    b = _parse_decimal(str(chk.get("b", "")))
                    expected = _parse_decimal(str(chk.get("total", "")))
                    if a is None or b is None or expected is None or not _product_matches(a, b, expected):
                        issues.append(
                            {
                                "type": "decimal_mismatch",
                                "page": page["page"],
                                "block_id": block["block_id"],
                                "check": dict(chk),
                            }
                        )
                elif kind == "sum":
                    raw_vals = [_parse_decimal(str(v)) for v in chk.get("terms", [])]
                    expected = _parse_decimal(str(chk.get("total", "")))
                    vals = [v for v in raw_vals if v is not None]
                    if (
                        not raw_vals
                        or len(vals) != len(raw_vals)
                        or expected is None
                        or sum(vals, Decimal(0)) != expected
                    ):
                        issues.append(
                            {
                                "type": "decimal_sum_mismatch",
                                "page": page["page"],
                                "block_id": block["block_id"],
                                "check": dict(chk),
                            }
                        )
    return issues


def audit_geometry(
    pages: Sequence[Mapping[str, Any]],
    reference_boxes_by_page: Mapping[int, Sequence[tuple[float, float, float, float]]],
    *,
    min_set_iou: float = 0.5,
    max_uncovered_io_new: float = 0.5,
) -> list[dict[str, Any]]:
    """Flags ink regions present in Poppler/Tesseract boxes that are missing from draft."""
    issues: list[dict[str, Any]] = []
    pages_by_no = {int(page["page"]): page for page in pages}
    for pno, raw_refs in sorted(reference_boxes_by_page.items()):
        ref_boxes = list(raw_refs)
        if not ref_boxes:
            continue
        if pno not in pages_by_no:
            issues.append({"type": "missing_page", "page": pno, "ref_count": len(ref_boxes)})
            continue
        page = pages_by_no[pno]
        draft_boxes = [
            (float(b["bbox"][0]), float(b["bbox"][1]), float(b["bbox"][2]), float(b["bbox"][3]))
            for b in page.get("blocks", [])
            if b.get("bbox")
        ]
        if not draft_boxes:
            issues.append({"type": "missing_all_boxes", "page": pno, "ref_count": len(ref_boxes)})
            continue
        overall_set_iou = set_iou(ref_boxes, draft_boxes)
        page_issue_count = 0
        for idx, rbox in enumerate(ref_boxes):
            best_io_new = max((io_new(dbox, rbox) for dbox in draft_boxes), default=0.0)
            if best_io_new < max_uncovered_io_new:
                page_issue_count += 1
                issues.append(
                    {
                        "type": "missed_reference_region",
                        "page": pno,
                        "ref_index": idx,
                        "bbox": list(rbox),
                        "best_io_new": round(best_io_new, 4),
                        "page_set_iou": round(overall_set_iou, 4),
                    }
                )
        if overall_set_iou < min_set_iou and page_issue_count == 0:
            issues.append(
                {
                    "type": "low_page_set_iou",
                    "page": pno,
                    "page_set_iou": round(overall_set_iou, 4),
                    "min_set_iou": min_set_iou,
                }
            )
    return issues


class SilverToGoldPipeline:
    def __init__(
        self,
        *,
        draft_provider: VisionDraftProvider | None = None,
        arbiter: Arbiter | None = None,
        min_set_iou: float = 0.5,
        l3_model_family: str | None = None,
    ) -> None:
        self.draft_provider = draft_provider
        self.arbiter = arbiter
        self.min_set_iou = min_set_iou
        self.l3_model_family = l3_model_family

    def build_silver(
        self,
        *,
        snapshot_id: str,
        source_sha: str,
        family_id: str,
        cohort: str,
        pages: Sequence[dict[str, Any]] | None = None,
        page_images: Sequence[Any] = (),
        generator: str = "agy-neon",
        model: str | None = "neon",
        generator_mode: str = "vlm",
        l3_model_family: str | None = None,
    ) -> dict[str, Any]:
        eff_l3 = l3_model_family if l3_model_family is not None else self.l3_model_family
        validate_cross_family_silver(model, eff_l3, generator_mode=generator_mode)
        if pages is None:
            if self.draft_provider is None:
                raise ValueError("either pages or draft_provider is required")
            pages = self.draft_provider.draft_pages(source_sha, page_images)
        return validate_snapshot(
            {
                "schema": "reference-snapshot/1",
                "snapshot_id": snapshot_id,
                "source_sha": source_sha,
                "family_id": family_id,
                "cohort": cohort,
                "status": "silver",
                "provenance": {
                    "generator": generator,
                    "model": model,
                    "generator_mode": generator_mode,
                    "l3_model_family": eff_l3,
                    "discrepancies": [],
                },
                "pages": list(pages),
            }
        )

    def promote(
        self,
        silver: Mapping[str, Any],
        *,
        reference_boxes_by_page: Mapping[int, Sequence[tuple[float, float, float, float]]] | None = None,
        reviewer: str | None = "decimal+geom-audit",
        l3_model_family: str | None = None,
        require_human_approval: bool = False,
    ) -> dict[str, Any]:
        snap = validate_snapshot(silver)
        eff_l3 = l3_model_family if l3_model_family is not None else self.l3_model_family
        validate_cross_family_silver(
            snap["provenance"].get("model"),
            eff_l3 or snap["provenance"].get("l3_model_family"),
            generator_mode=str(snap["provenance"].get("generator_mode", "vlm")),
        )
        discrepancies = audit_table_decimals(snap["pages"])
        if reference_boxes_by_page:
            discrepancies.extend(audit_geometry(snap["pages"], reference_boxes_by_page, min_set_iou=self.min_set_iou))
        unresolved: list[dict[str, Any]] = []
        for disc in discrepancies:
            if self.arbiter is not None:
                verdict = self.arbiter.resolve(disc)
                if verdict.get("resolved") is True:
                    continue
                unresolved.append({**disc, "verdict": verdict})
            else:
                unresolved.append(disc)
        if require_human_approval:
            snap["status"] = "disputed" if unresolved else "silver"
            snap["provenance"] = {
                **snap["provenance"],
                "reviewer": None,
                "human_verified": False,
                "auto_audit": "clean" if not unresolved else "has_discrepancies",
                "discrepancies": unresolved,
            }
        else:
            snap["status"] = "gold_verified" if not unresolved else "disputed"
            snap["provenance"] = {
                **snap["provenance"],
                "reviewer": reviewer,
                "discrepancies": unresolved,
            }
        return validate_snapshot(snap)
