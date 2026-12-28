"""Three-tier Page Stream Segmentation (PSS):
Tier 1 O(N) structural rules -> Tier 2 Dual-Tower ONNX + Linear-Chain CRF + Beta + HG-CRC
-> Tier 3 compact RICoT window (gpu-hybrid) or fail-closed `boundary_ambiguous_gap` (cpu-only).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from adapters.ocr.pipeline.headers import text_similarity as text_similarity
from adapters.ocr.pipeline.headers import tokenize_num_slots
from adapters.ocr.pipeline.incremental import GraphLink, PartGapRecord
from adapters.ocr.pipeline.manifests import STITCHING_ENGINES_DIR as STITCHING_ENGINES_DIR
from adapters.ocr.pipeline.manifests import verify_stitching_manifests as verify_stitching_manifests
from adapters.ocr.pipeline.pss_models import (
    DEFAULT_HG_CRC_ALPHA as DEFAULT_HG_CRC_ALPHA,
)
from adapters.ocr.pipeline.pss_models import (
    DEFAULT_HG_CRC_N_MIN as DEFAULT_HG_CRC_N_MIN,
)
from adapters.ocr.pipeline.pss_models import (
    DEFAULT_RICOT_W_MAX,
    BetaCalibrator,
    ClusteredHgCrc,
    LinearChainBoundaryCrf,
    PssDualTowerRuntime,
    _cpu_dual_tower_score,
    build_ricot_window,
)
from adapters.ocr.pipeline.pss_models import (
    DualTowerResult as DualTowerResult,
)
from adapters.ocr.pipeline.pss_models import (
    HgCrcThresholds as HgCrcThresholds,
)
from adapters.ocr.pipeline.pss_models import (
    _sigmoid as _sigmoid,
)
from adapters.ocr.pipeline.summary import PageStructuralSummary

_METHOD_PSS = hashlib.sha256(b"pss-3tier-hg-crc/1").hexdigest()


@dataclass(frozen=True)
class BoundaryDecision:
    left_page: int
    right_page: int
    tier: int
    decision: str  # "CONT" | "NEW_DOC" | "BOUNDARY_GAP"
    prob_new_doc: float
    reason: str


@dataclass(frozen=True)
class PssResult:
    segments: tuple[tuple[int, ...], ...]
    decisions: tuple[BoundaryDecision, ...]
    links: tuple[GraphLink, ...]
    gaps: tuple[PartGapRecord, ...]
    gray_zone_ratio: float
    cold_start: bool
    dual_tower_status: str


def _tier1_rule(
    left: PageStructuralSummary, right: PageStructuralSummary, hard_barriers: frozenset[tuple[int, int]]
) -> tuple[str | None, str]:
    if (left.page_no, right.page_no) in hard_barriers:
        return "NEW_DOC", "hard_barrier_missing_page_gap"
    if left.outline_titles and right.outline_titles and left.outline_titles[0] != right.outline_titles[0]:
        return "NEW_DOC", "outline_top_level_transition"
    if right.has_title_block:
        return "NEW_DOC", "explicit_title_block"
    if (
        right.page_number_label is not None
        and right.page_number_label[0] == 1
        and left.page_number_label is not None
        and left.page_number_label[0] >= 1
    ):
        return "NEW_DOC", "page_number_reset"
    if (
        left.carry_forward is not None
        and right.brought_forward is not None
        and left.carry_forward == right.brought_forward
        and left.top_lines
        and right.top_lines
        and tokenize_num_slots(left.top_lines[0]) == tokenize_num_slots(right.top_lines[0])
    ):
        return "CONT", "cf_eq_bf_same_header"
    if left.page_number_label is not None and right.page_number_label is not None:
        pu, tu = left.page_number_label
        pv, tv = right.page_number_label
        if (
            tu is not None
            and tv is not None
            and tu == tv
            and pv == pu + 1
            and left.table_col_types == right.table_col_types
        ):
            return "CONT", "consecutive_pagination_same_schema"
    return None, "defer_tier2"


def _score_boundary_stream(
    summaries: Sequence[PageStructuralSummary],
    barriers: frozenset[tuple[int, int]],
    dual_tower: PssDualTowerRuntime | None,
) -> tuple[list[tuple[str | None, str]], list[float], str]:
    tier1: list[tuple[str | None, str]] = []
    raw_scores: list[float] = []
    dt_status = "CPU_FALLBACK"
    for left, right in zip(summaries, summaries[1:], strict=False):
        t1_dec, t1_reason = _tier1_rule(left, right, barriers)
        tier1.append((t1_dec, t1_reason))
        if t1_dec == "NEW_DOC":
            raw_scores.append(0.99)
        elif t1_dec == "CONT":
            raw_scores.append(0.01)
        elif dual_tower is not None:
            dt_res = dual_tower.score_pair(left, right)
            dt_status = dt_res.status
            raw_scores.append(
                dt_res.score
                if (dt_res.status == "OK" and dt_res.score is not None)
                else _cpu_dual_tower_score(left, right)
            )
        else:
            raw_scores.append(_cpu_dual_tower_score(left, right))
    return tier1, raw_scores, dt_status


def _resolve_boundary_tier(
    idx: int,
    t1_dec: str | None,
    t1_reason: str,
    crf_marginal: float,
    *,
    summaries: Sequence[PageStructuralSummary],
    cal: BetaCalibrator,
    crc: ClusteredHgCrc,
    profile: str,
    ricot_resolver: Callable[[tuple[PageStructuralSummary, ...], int], str | None] | None,
    ricot_w_max: int,
) -> tuple[str, int, float, str, bool]:
    if t1_dec is not None:
        return t1_dec, 1, (0.99 if t1_dec == "NEW_DOC" else 0.01), t1_reason, False
    prob = round(cal.calibrate(crf_marginal), 6)
    crc_cls = crc.classify(prob)
    if crc_cls in ("CONT", "NEW_DOC"):
        return crc_cls, 2, prob, f"tier2_crf_hg_crc_{crc_cls.lower()}", False
    if profile == "gpu-hybrid" and ricot_resolver is not None:
        res = ricot_resolver(build_ricot_window(summaries, idx, w_max=ricot_w_max), idx)
        if res in ("CONT", "NEW_DOC"):
            return res, 3, prob, "tier3_ricot_resolved", True
    return "BOUNDARY_GAP", 3, prob, "boundary_ambiguous_gap", True


def segment_page_stream(
    summaries: Sequence[PageStructuralSummary],
    *,
    snap: str,
    hard_barriers: frozenset[tuple[int, int]] | Sequence[tuple[int, int]] = (),
    profile: str = "cpu-only",
    dual_tower: PssDualTowerRuntime | None = None,
    calibrator: BetaCalibrator | None = None,
    hg_crc: ClusteredHgCrc | None = None,
    ricot_resolver: Callable[[tuple[PageStructuralSummary, ...], int], str | None] | None = None,
    ricot_w_max: int = DEFAULT_RICOT_W_MAX,
) -> PssResult:
    """Segment a page stream into subdocuments via 3-tier PSS with zero merges across gaps."""
    if not summaries:
        return PssResult((), (), (), (), 0.0, True, "SKIPPED")
    if len(summaries) == 1:
        return PssResult(((summaries[0].page_no,),), (), (), (), 0.0, True, "SKIPPED")
    if ricot_w_max > DEFAULT_RICOT_W_MAX or ricot_w_max < 2:
        raise ValueError(f"ricot_w_max_out_of_range:{ricot_w_max}")

    cal = calibrator if calibrator is not None else BetaCalibrator()
    crc = hg_crc if hg_crc is not None else ClusteredHgCrc()
    tier1, raw_scores, dt_status = _score_boundary_stream(summaries, frozenset(hard_barriers), dual_tower)
    crf_marginals = LinearChainBoundaryCrf().marginals(raw_scores)

    decisions: list[BoundaryDecision] = []
    links: list[GraphLink] = []
    gaps: list[PartGapRecord] = []
    gray_count = 0

    for idx, ((left, right), (t1_dec, t1_reason)) in enumerate(
        zip(zip(summaries, summaries[1:], strict=False), tier1, strict=False)
    ):
        dec, tier, prob, reason, is_gray = _resolve_boundary_tier(
            idx,
            t1_dec,
            t1_reason,
            crf_marginals[idx],
            summaries=summaries,
            cal=cal,
            crc=crc,
            profile=profile,
            ricot_resolver=ricot_resolver,
            ricot_w_max=ricot_w_max,
        )
        gray_count += int(is_gray)
        if dec == "BOUNDARY_GAP":
            proof = hashlib.sha256(
                json.dumps({"left": left.page_no, "right": right.page_no, "prob": prob}, sort_keys=True).encode("utf-8")
            ).hexdigest()
            gaps.append(
                PartGapRecord(
                    snap=snap,
                    part=f"pss-gap-{left.page_no}-{right.page_no}",
                    ordinal=len(summaries) + len(gaps) + 1,
                    locator={
                        "kind": "boundary_ambiguous_gap",
                        "left_page": left.page_no,
                        "right_page": right.page_no,
                        "prob": prob,
                    },
                    acl="acl",
                    reason="boundary_ambiguous_gap",
                    proof=proof,
                    blocks=0,
                    state="gap",
                )
            )
        decisions.append(BoundaryDecision(left.page_no, right.page_no, tier, dec, prob, reason))
        rel = "same_subdoc" if dec == "CONT" else "subdoc_boundary"
        cert = (1.0 - prob) if dec == "CONT" else prob
        links.append(
            GraphLink(
                src=snap,
                a=left.anchor_ref,
                dst=snap,
                b=right.anchor_ref,
                relation=rel,
                method=_METHOD_PSS,
                certainty=max(0.0, min(1.0, cert)),
            )
        )

    segments: list[list[int]] = [[summaries[0].page_no]]
    for d in decisions:
        if d.decision == "CONT":
            segments[-1].append(d.right_page)
        else:
            segments.append([d.right_page])

    return PssResult(
        segments=tuple(tuple(seg) for seg in segments),
        decisions=tuple(decisions),
        links=tuple(links),
        gaps=tuple(gaps),
        gray_zone_ratio=round(gray_count / len(decisions), 6),
        cold_start=crc.thresholds.cold_start,
        dual_tower_status=dt_status,
    )
