"""Silver -> Gold reference-snapshot/1 pipeline.

1. Strong visual model (Neon-class via AGY or pluggable VisionDraftProvider) drafts `silver`.
2. Decimal arithmetic critic checks table row/column totals.
3. Pixel-geometric audit (set_IoU / IoNew) compares draft boxes against Poppler/Tesseract boxes.
4. Pluggable Arbiter resolves remaining discrepancies; promotes to `gold_verified` iff 0 remain.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP
import re
from typing import Any, Protocol

from adapters.ocr.layout.alignment import io_new, set_iou
from tools.eval.snapshots import validate_snapshot

_NUM_RE = re.compile(r"-?[0-9][0-9\s\u00a0]*(?:[.,][0-9]+)?")


class VisionDraftProvider(Protocol):
    def draft_pages(self, source_sha: str, page_images: Sequence[Any]) -> list[dict[str, Any]]: ...


class Arbiter(Protocol):
    def resolve(self, discrepancy: Mapping[str, Any]) -> dict[str, Any]: ...


class AgyNeonDraftProvider:
    """Adapter delegating silver draft creation to an injected AGY direct adapter."""

    def __init__(self, agy_adapter: Any, parser: Callable[[dict[str, Any], int], dict[str, Any]]) -> None:
        self.agy_adapter = agy_adapter
        self.parser = parser

    def draft_pages(self, source_sha: str, page_images: Sequence[Any]) -> list[dict[str, Any]]:
        pages: list[dict[str, Any]] = []
        for idx, bundle in enumerate(page_images, 1):
            res = self.agy_adapter.run_bundle(bundle)
            if res.status != "OK":
                raise RuntimeError(f"silver_draft_failed:page_{idx}:{res.status}")
            pages.append(self.parser(dict(res.observations[0]), idx))
        return pages


def _parse_decimal(text: str) -> Decimal | None:
    match = _NUM_RE.fullmatch(" ".join((text or "").split()))
    if not match:
        return None
    raw = match.group(0).replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        return Decimal(raw)
    except InvalidOperation:
        return None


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
    """Checks explicit qty * price == total or numeric_checks attached to blocks."""
    issues: list[dict[str, Any]] = []
    for page in pages:
        for block in page.get("blocks", []):
            for chk in block.get("numeric_checks", []):
                kind = chk.get("kind")
                if kind == "product":
                    a = _parse_decimal(str(chk.get("a", "")))
                    b = _parse_decimal(str(chk.get("b", "")))
                    expected = _parse_decimal(str(chk.get("total", "")))
                    if a is None or b is None or expected is None or not _product_matches(a, b, expected):
                        issues.append({
                            "type": "decimal_mismatch",
                            "page": page["page"],
                            "block_id": block["block_id"],
                            "check": dict(chk),
                        })
                elif kind == "sum":
                    vals = [_parse_decimal(str(v)) for v in chk.get("terms", [])]
                    expected = _parse_decimal(str(chk.get("total", "")))
                    if not vals or any(v is None for v in vals) or expected is None or sum(vals, Decimal(0)) != expected:
                        issues.append({
                            "type": "decimal_sum_mismatch",
                            "page": page["page"],
                            "block_id": block["block_id"],
                            "check": dict(chk),
                        })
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
        draft_boxes = [tuple(float(v) for v in b["bbox"]) for b in page.get("blocks", []) if b.get("bbox")]
        if not draft_boxes:
            issues.append({"type": "missing_all_boxes", "page": pno, "ref_count": len(ref_boxes)})
            continue
        overall_set_iou = set_iou(ref_boxes, draft_boxes)
        page_issue_count = 0
        for idx, rbox in enumerate(ref_boxes):
            best_io_new = max((io_new(dbox, rbox) for dbox in draft_boxes), default=0.0)
            if best_io_new < max_uncovered_io_new:
                page_issue_count += 1
                issues.append({
                    "type": "missed_reference_region",
                    "page": pno,
                    "ref_index": idx,
                    "bbox": list(rbox),
                    "best_io_new": round(best_io_new, 4),
                    "page_set_iou": round(overall_set_iou, 4),
                })
        if overall_set_iou < min_set_iou and page_issue_count == 0:
            issues.append({
                "type": "low_page_set_iou",
                "page": pno,
                "page_set_iou": round(overall_set_iou, 4),
                "min_set_iou": min_set_iou,
            })
    return issues


class SilverToGoldPipeline:
    def __init__(
        self,
        *,
        draft_provider: VisionDraftProvider | None = None,
        arbiter: Arbiter | None = None,
        min_set_iou: float = 0.5,
    ) -> None:
        self.draft_provider = draft_provider
        self.arbiter = arbiter
        self.min_set_iou = min_set_iou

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
    ) -> dict[str, Any]:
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
                "provenance": {"generator": generator, "model": model, "discrepancies": []},
                "pages": list(pages),
            }
        )

    def promote(
        self,
        silver: Mapping[str, Any],
        *,
        reference_boxes_by_page: Mapping[int, Sequence[tuple[float, float, float, float]]] | None = None,
        reviewer: str = "decimal+geom-audit",
    ) -> dict[str, Any]:
        snap = validate_snapshot(silver)
        discrepancies = audit_table_decimals(snap["pages"])
        if reference_boxes_by_page:
            discrepancies.extend(
                audit_geometry(snap["pages"], reference_boxes_by_page, min_set_iou=self.min_set_iou)
            )
        unresolved: list[dict[str, Any]] = []
        for disc in discrepancies:
            if self.arbiter is not None:
                verdict = self.arbiter.resolve(disc)
                if verdict.get("resolved") is True:
                    continue
                unresolved.append({**disc, "verdict": verdict})
            else:
                unresolved.append(disc)
        snap["status"] = "gold_verified" if not unresolved else "disputed"
        snap["provenance"] = {
            **snap["provenance"],
            "reviewer": reviewer,
            "discrepancies": unresolved,
        }
        return validate_snapshot(snap)
