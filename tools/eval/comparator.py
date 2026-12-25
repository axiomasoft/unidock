"""Two-level order-independent comparator for reference-snapshot/1.

Level 1 (deterministic, 0 tokens): optimal geometric + role matching independent of
block ordering, table topology (row/col/rowspan/colspan) diff, and Decimal-exact
critical field verification.
Level 2 (agent arbiter on residual gray_zone only): separates `layout_equivalent`
from `semantic_loss`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import re
from typing import Any

from adapters.ocr.layout.alignment import box_iou

_NUM_RE = re.compile(r"-?[0-9][0-9\s\u00a0]*(?:[.,][0-9]+)?")


def _norm_text(text: str) -> str:
    return " ".join((text or "").split()).casefold().replace("ё", "е")


def _norm_decimal(text: str) -> Decimal | None:
    m = _NUM_RE.fullmatch(" ".join((text or "").split()))
    if not m:
        return None
    raw = m.group(0).replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        return Decimal(raw)
    except InvalidOperation:
        return None


def _texts_equal(expected: str, actual: str, *, critical: bool) -> bool:
    if critical:
        d_exp, d_act = _norm_decimal(expected), _norm_decimal(actual)
        if d_exp is not None and d_act is not None:
            return d_exp == d_act
        return " ".join(expected.split()) == " ".join(actual.split())
    return _norm_text(expected) == _norm_text(actual)


def _table_signature(table: Mapping[str, Any] | None) -> list[tuple[int, int, int, int, str, bool]]:
    if not table:
        return []
    cells = [
        (
            int(c["row"]),
            int(c["col"]),
            int(c.get("rowspan", 1)),
            int(c.get("colspan", 1)),
            str(c.get("text", "")),
            bool(c.get("critical", False)),
        )
        for c in table.get("cells", [])
    ]
    return sorted(cells)


@dataclass(frozen=True)
class ComparisonReport:
    matched: int
    critical_mismatches: tuple[dict[str, Any], ...] = ()
    missing_blocks: tuple[dict[str, Any], ...] = ()
    extra_blocks: tuple[dict[str, Any], ...] = ()
    layout_equivalent: tuple[dict[str, Any], ...] = ()
    semantic_losses: tuple[dict[str, Any], ...] = ()
    unresolved_gray_zone: tuple[dict[str, Any], ...] = ()
    arbiter_calls: int = 0
    topology_diffs: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    @property
    def passed(self) -> bool:
        return (
            not self.critical_mismatches
            and not self.missing_blocks
            and not self.semantic_losses
            and not self.unresolved_gray_zone
            and not self.topology_diffs
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "matched": self.matched,
            "critical_mismatches": list(self.critical_mismatches),
            "missing_blocks": list(self.missing_blocks),
            "extra_blocks": list(self.extra_blocks),
            "layout_equivalent": list(self.layout_equivalent),
            "semantic_losses": list(self.semantic_losses),
            "unresolved_gray_zone": list(self.unresolved_gray_zone),
            "topology_diffs": list(self.topology_diffs),
            "arbiter_calls": self.arbiter_calls,
        }


class TwoLevelComparator:
    """Order-independent geometric + topology comparator with gray-zone-only Level 2 arbiter."""

    def __init__(
        self,
        *,
        min_iou: float = 0.5,
        arbiter: Callable[[dict[str, Any]], str] | None = None,
    ) -> None:
        self.min_iou = min_iou
        self.arbiter = arbiter

    def _compare_table(
        self,
        page_no: int,
        block_id: str,
        exp_table: Mapping[str, Any] | None,
        act_table: Mapping[str, Any] | None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        if not exp_table and not act_table:
            return [], [], []
        topo_diffs: list[dict[str, Any]] = []
        crit_diffs: list[dict[str, Any]] = []
        gray_diffs: list[dict[str, Any]] = []
        exp_sig = _table_signature(exp_table)
        act_sig = _table_signature(act_table)
        exp_map: dict[tuple[int, int], tuple[int, int, str, bool]] = {}
        act_map: dict[tuple[int, int], tuple[int, int, str, bool]] = {}
        for r, c, rs, cs, txt, crit in exp_sig:
            if (r, c) in exp_map:
                topo_diffs.append({"page": page_no, "block_id": block_id, "coord": [r, c], "reason": "duplicate_cell_coord"})
                return topo_diffs, crit_diffs, gray_diffs
            exp_map[(r, c)] = (rs, cs, txt, crit)
        for r, c, rs, cs, txt, crit in act_sig:
            if (r, c) in act_map:
                topo_diffs.append({"page": page_no, "block_id": block_id, "coord": [r, c], "reason": "duplicate_cell_coord"})
                return topo_diffs, crit_diffs, gray_diffs
            act_map[(r, c)] = (rs, cs, txt, crit)
        if set(exp_map) != set(act_map):
            topo_diffs.append({"page": page_no, "block_id": block_id, "reason": "cell_coords_mismatch"})
            return topo_diffs, crit_diffs, gray_diffs
        for coord, (rs, cs, txt, crit) in exp_map.items():
            a_rs, a_cs, a_txt, _ = act_map[coord]
            if (rs, cs) != (a_rs, a_cs):
                topo_diffs.append({
                    "page": page_no,
                    "block_id": block_id,
                    "coord": list(coord),
                    "reason": "span_mismatch",
                })
            elif not _texts_equal(txt, a_txt, critical=crit):
                if crit:
                    crit_diffs.append({
                        "page": page_no,
                        "block_id": block_id,
                        "coord": list(coord),
                        "expected": txt,
                        "actual": a_txt,
                    })
                else:
                    gray_diffs.append({
                        "page": page_no,
                        "block_id": block_id,
                        "coord": list(coord),
                        "expected_role": "cell",
                        "actual_role": "cell",
                        "expected_text": txt,
                        "actual_text": a_txt,
                    })
        return topo_diffs, crit_diffs, gray_diffs

    def compare(self, expected: Mapping[str, Any], actual: Mapping[str, Any]) -> ComparisonReport:
        exp_pages = {int(p["page"]): p for p in expected.get("pages", [])}
        act_pages = {int(p["page"]): p for p in actual.get("pages", [])}

        matched = 0
        critical_mismatches: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        extra: list[dict[str, Any]] = []
        gray_zone: list[dict[str, Any]] = []
        topology_diffs: list[dict[str, Any]] = []

        for page_no in sorted(set(exp_pages) | set(act_pages)):
            e_blocks = list(exp_pages.get(page_no, {}).get("blocks", []))
            a_blocks = list(act_pages.get(page_no, {}).get("blocks", []))

            # Greedy maximum-IoU matching completely independent of list ordering.
            pairs: list[tuple[float, int, int]] = []
            for ei, eb in enumerate(e_blocks):
                e_box = tuple(float(v) for v in eb["bbox"])
                for ai, ab in enumerate(a_blocks):
                    a_box = tuple(float(v) for v in ab["bbox"])
                    score = box_iou(e_box, a_box)
                    if score >= self.min_iou:
                        role_bonus = 0.01 if eb["role"] == ab["role"] else 0.0
                        pairs.append((score + role_bonus, ei, ai))
            pairs.sort(key=lambda t: (-t[0], t[1], t[2]))
            used_e: set[int] = set()
            used_a: set[int] = set()
            for _, ei, ai in pairs:
                if ei in used_e or ai in used_a:
                    continue
                used_e.add(ei)
                used_a.add(ai)
                eb, ab = e_blocks[ei], a_blocks[ai]
                is_crit = eb.get("criticality") == "critical"

                t_diffs, c_diffs, g_diffs = self._compare_table(
                    page_no, eb["block_id"], eb.get("table"), ab.get("table")
                )
                topology_diffs.extend(t_diffs)
                critical_mismatches.extend(c_diffs)
                gray_zone.extend(g_diffs)

                if _texts_equal(eb["text"], ab["text"], critical=is_crit):
                    matched += 1
                elif is_crit:
                    critical_mismatches.append({
                        "page": page_no,
                        "block_id": eb["block_id"],
                        "role": eb["role"],
                        "expected": eb["text"],
                        "actual": ab["text"],
                    })
                else:
                    gray_zone.append({
                        "page": page_no,
                        "block_id": eb["block_id"],
                        "expected_role": eb["role"],
                        "actual_role": ab["role"],
                        "expected_text": eb["text"],
                        "actual_text": ab["text"],
                    })

            for ei, eb in enumerate(e_blocks):
                if ei not in used_e:
                    missing.append({"page": page_no, "block_id": eb["block_id"], "role": eb["role"]})
            for ai, ab in enumerate(a_blocks):
                if ai not in used_a:
                    extra.append({"page": page_no, "block_id": ab["block_id"], "role": ab["role"]})

        # Level 2: invoke arbiter ONLY on residual gray_zone.
        layout_eq: list[dict[str, Any]] = []
        semantic_loss: list[dict[str, Any]] = []
        unresolved: list[dict[str, Any]] = []
        arbiter_calls = 0
        for item in gray_zone:
            if self.arbiter is None:
                unresolved.append(item)
                continue
            arbiter_calls += 1
            verdict = self.arbiter(item)
            if verdict == "layout_equivalent":
                layout_eq.append(item)
            elif verdict == "semantic_loss":
                semantic_loss.append(item)
            else:
                unresolved.append({**item, "verdict": verdict})

        return ComparisonReport(
            matched=matched,
            critical_mismatches=tuple(critical_mismatches),
            missing_blocks=tuple(missing),
            extra_blocks=tuple(extra),
            layout_equivalent=tuple(layout_eq),
            semantic_losses=tuple(semantic_loss),
            unresolved_gray_zone=tuple(unresolved),
            arbiter_calls=arbiter_calls,
            topology_diffs=tuple(topology_diffs),
        )
