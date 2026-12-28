"""Two-level order-independent comparator with Level-1 5-component veto vector and swap-A/B.

Level 1 (deterministic, 0 tokens):
  - Key-bound Exact Decimal
  - Scale-Normalized Exact Decimal
  - Silent-Swap Detector (equal-sum permutations caught)
  - State-Tetrad Exact Match (present | zero | empty | absent | gap)
  - Author-Error Faithfulness (no silent correction of authored discrepancies)
  - Global Modifier Recall
  - Reading-Order DAG (ISDR/GSDR + XY-Cut++; independent blocks with set_IoU >= 0.85 pass)
Diagnostics (non-blocking): GriTS_Top, GriTS_Loc, TEDS-Struct, CDM, ISDR, GSDR.
Level 2 (gray_zone only): Cross-family / PoLL judge, temp=0, mandatory swap-A/B.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from tools.eval.comparator_checks import (
    CrossFamilyArbiter,
    PollArbiter,
    adjudicate_with_swap_ab,
    check_global_modifiers,
    check_state_tetrad,
    evaluate_reading_order_dag,
    norm_decimal,
)
from tools.eval.comparator_tables import (
    _table_signature,
    _texts_equal,
    check_numeric_veto,
    compare_table,
    match_blocks,
)

__all__ = [
    "ComparisonReport",
    "CrossFamilyArbiter",
    "PollArbiter",
    "TwoLevelComparator",
    "_table_signature",
    "_texts_equal",
]

_VETO_KEYS = (
    "key_bound_exact_decimal",
    "scale_normalized_exact_decimal",
    "silent_swap_detector",
    "state_tetrad_exact_match",
    "author_error_faithfulness",
    "global_modifier_recall",
)


@dataclass(frozen=True)
class ComparisonReport:
    matched: int
    critical_mismatches: tuple[dict[str, Any], ...] = ()
    missing_blocks: tuple[dict[str, Any], ...] = ()
    extra_blocks: tuple[dict[str, Any], ...] = ()
    layout_equivalent: tuple[dict[str, Any], ...] = ()
    semantic_losses: tuple[dict[str, Any], ...] = ()
    unresolved_gray_zone: tuple[dict[str, Any], ...] = ()
    human_escalations: tuple[dict[str, Any], ...] = ()
    reading_order_violations: tuple[dict[str, Any], ...] = ()
    arbiter_calls: int = 0
    arbiter_raw_invocations: int = 0
    swap_ab_checks: int = 0
    topology_diffs: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    veto_vector: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)

    @property
    def veto_triggered(self) -> bool:
        return any(bool(v) for v in self.veto_vector.values())

    @property
    def passed(self) -> bool:
        return (
            not self.critical_mismatches
            and not self.veto_triggered
            and not self.missing_blocks
            and not self.semantic_losses
            and not self.unresolved_gray_zone
            and not self.human_escalations
            and not self.reading_order_violations
            and not self.topology_diffs
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "matched": self.matched,
            "veto_triggered": self.veto_triggered,
            "veto_vector": {k: list(v) for k, v in self.veto_vector.items()},
            "critical_mismatches": list(self.critical_mismatches),
            "missing_blocks": list(self.missing_blocks),
            "extra_blocks": list(self.extra_blocks),
            "layout_equivalent": list(self.layout_equivalent),
            "semantic_losses": list(self.semantic_losses),
            "unresolved_gray_zone": list(self.unresolved_gray_zone),
            "human_escalations": list(self.human_escalations),
            "reading_order_violations": list(self.reading_order_violations),
            "topology_diffs": list(self.topology_diffs),
            "arbiter_calls": self.arbiter_calls,
            "arbiter_raw_invocations": self.arbiter_raw_invocations,
            "swap_ab_checks": self.swap_ab_checks,
            "diagnostics": dict(self.diagnostics),
        }


class TwoLevelComparator:
    """Order-independent Level-1 veto comparator with gray-zone-only swap-A/B Level 2."""

    def __init__(
        self,
        *,
        min_iou: float = 0.5,
        arbiter: Callable[[dict[str, Any]], str] | None = None,
    ) -> None:
        self.min_iou = min_iou
        self.arbiter = arbiter

    def _check_numeric_veto(
        self,
        exp_item: Mapping[str, Any],
        act_item: Mapping[str, Any],
        exp_mods: list[Mapping[str, Any]],
        act_mods: list[Mapping[str, Any]],
        *,
        location: dict[str, Any],
        veto: dict[str, list[dict[str, Any]]],
    ) -> bool:
        """Apply exact decimal, scale-normalized, and author-error checks. Returns True if mismatch."""
        return check_numeric_veto(exp_item, act_item, exp_mods, act_mods, location=location, veto=veto)

    def _compare_table(
        self,
        page_no: int,
        block_id: str,
        exp_table: Mapping[str, Any] | None,
        act_table: Mapping[str, Any] | None,
        exp_mods: list[Mapping[str, Any]],
        act_mods: list[Mapping[str, Any]],
        veto: dict[str, list[dict[str, Any]]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], float]:
        return compare_table(page_no, block_id, exp_table, act_table, exp_mods, act_mods, veto)

    def _match_blocks(
        self,
        e_blocks: list[Mapping[str, Any]],
        a_blocks: list[Mapping[str, Any]],
    ) -> tuple[list[tuple[float, int, int]], set[int], set[int]]:
        return match_blocks(e_blocks, a_blocks, min_iou=self.min_iou)

    def _compare_page(
        self,
        page_no: int,
        ep: Mapping[str, Any],
        ap: Mapping[str, Any],
        doc_exp_mods: list[Mapping[str, Any]],
        doc_act_mods: list[Mapping[str, Any]],
        veto: dict[str, list[dict[str, Any]]],
        acc: dict[str, Any],
    ) -> None:
        e_mods = doc_exp_mods + list(ep.get("global_modifiers", []))
        a_mods = doc_act_mods + list(ap.get("global_modifiers", []))
        veto["global_modifier_recall"].extend(
            check_global_modifiers(
                list(ep.get("global_modifiers", [])),
                list(ap.get("global_modifiers", [])),
                scope_label=f"page_{page_no}",
            )
        )
        e_blocks = list(ep.get("blocks", []))
        a_blocks = list(ap.get("blocks", []))
        matched_pairs, used_e, used_a = self._match_blocks(e_blocks, a_blocks)
        matched_e_to_a: dict[str, int] = {}

        for raw_iou, ei, ai in matched_pairs:
            eb, ab = e_blocks[ei], a_blocks[ai]
            matched_e_to_a[str(eb["block_id"])] = ai
            acc["grits_loc"].append(raw_iou)
            t_diffs, c_diffs, g_diffs, g_top = self._compare_table(
                page_no, eb["block_id"], eb.get("table"), ab.get("table"), e_mods, a_mods, veto
            )
            acc["topology"].extend(t_diffs)
            acc["critical"].extend(c_diffs)
            acc["gray"].extend(g_diffs)
            if eb.get("table") or ab.get("table"):
                acc["grits_top"].append(g_top)

            is_crit = eb.get("criticality") == "critical" or bool(eb.get("author_error_in_source", False))
            has_both_tables = bool(eb.get("table")) and bool(ab.get("table"))
            table_prose_caption = (
                has_both_tables
                and norm_decimal(str(eb.get("text", ""))) is None
                and not bool(eb.get("author_error_in_source", False))
            )
            loc = {"page": page_no, "block_id": eb["block_id"], "role": eb["role"]}
            if table_prose_caption:
                t_err = check_state_tetrad(eb, ab, location=loc)
                if t_err is not None:
                    veto["state_tetrad_exact_match"].append(t_err)
                    acc["critical"].append({**loc, "expected": eb["text"], "actual": ab["text"]})
                elif not t_diffs and not c_diffs:
                    acc["matched"] += 1
            elif is_crit:
                if not self._check_numeric_veto(eb, ab, e_mods, a_mods, location=loc, veto=veto):
                    acc["matched"] += 1
                else:
                    acc["critical"].append({**loc, "expected": eb["text"], "actual": ab["text"]})
            else:
                t_err = check_state_tetrad(eb, ab, location=loc)
                if t_err is not None:
                    veto["state_tetrad_exact_match"].append(t_err)
                    acc["critical"].append({**loc, "expected": eb["text"], "actual": ab["text"]})
                elif _texts_equal(eb["text"], ab["text"], critical=False):
                    acc["matched"] += 1
                else:
                    acc["gray"].append(
                        {
                            "page": page_no,
                            "block_id": eb["block_id"],
                            "expected_role": eb["role"],
                            "actual_role": ab["role"],
                            "expected_text": eb["text"],
                            "actual_text": ab["text"],
                        }
                    )

        for ei, eb in enumerate(e_blocks):
            if ei not in used_e:
                acc["missing"].append({"page": page_no, "block_id": eb["block_id"], "role": eb["role"]})
        for ai, ab in enumerate(a_blocks):
            if ai not in used_a:
                acc["extra"].append({"page": page_no, "block_id": ab["block_id"], "role": ab["role"]})

        ro_violations, ro_diag = evaluate_reading_order_dag(page_no, ep, a_blocks, matched_e_to_a)
        acc["ro"].extend(ro_violations)
        acc["isdr"].append(ro_diag["isdr"])
        acc["gsdr"].append(ro_diag["gsdr"])
        acc["siou"].append(ro_diag["page_set_iou"])
        if ro_diag["dag_independent_reorders_allowed"] and matched_e_to_a:
            e_ids = [str(b["block_id"]) for b in e_blocks if str(b["block_id"]) in matched_e_to_a]
            a_order = [b_id for b_id, _ in sorted(matched_e_to_a.items(), key=lambda kv: kv[1])]
            if e_ids != a_order:
                acc["dag_reorders"].append(
                    {"page": page_no, "kind": "dag_independent_reorder", "set_iou": ro_diag["page_set_iou"]}
                )

    def _adjudicate_gray_zone(
        self,
        gray_zone: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int, int, int]:
        layout_eq: list[dict[str, Any]] = []
        semantic_loss: list[dict[str, Any]] = []
        unresolved: list[dict[str, Any]] = []
        escalations: list[dict[str, Any]] = []
        arbiter_calls = raw_invocations = swap_checks = 0
        for item in gray_zone:
            if self.arbiter is None:
                unresolved.append(item)
                continue
            arbiter_calls += 1
            swap_checks += 1
            raw_invocations += 2
            verdict, flipped = adjudicate_with_swap_ab(self.arbiter, item)
            if flipped or verdict == "human_escalation":
                esc = {**item, "verdict": "human_escalation", "swap_ab_flipped": flipped}
                escalations.append(esc)
                unresolved.append(esc)
            elif verdict == "layout_equivalent":
                layout_eq.append(item)
            elif verdict == "semantic_loss":
                semantic_loss.append(item)
            else:
                unresolved.append({**item, "verdict": verdict})
        return layout_eq, semantic_loss, unresolved, escalations, arbiter_calls, raw_invocations, swap_checks

    def compare(self, expected: Mapping[str, Any], actual: Mapping[str, Any]) -> ComparisonReport:
        veto: dict[str, list[dict[str, Any]]] = {k: [] for k in _VETO_KEYS}
        doc_exp_mods = list(expected.get("global_modifiers", []))
        doc_act_mods = list(actual.get("global_modifiers", []))
        veto["global_modifier_recall"].extend(
            check_global_modifiers(doc_exp_mods, doc_act_mods, scope_label="document")
        )
        exp_pages = {int(p["page"]): p for p in expected.get("pages", [])}
        act_pages = {int(p["page"]): p for p in actual.get("pages", [])}
        acc: dict[str, Any] = {
            "matched": 0,
            "critical": [],
            "missing": [],
            "extra": [],
            "gray": [],
            "topology": [],
            "ro": [],
            "grits_top": [],
            "grits_loc": [],
            "isdr": [],
            "gsdr": [],
            "siou": [],
            "dag_reorders": [],
        }
        for page_no in sorted(set(exp_pages) | set(act_pages)):
            self._compare_page(
                page_no,
                exp_pages.get(page_no, {}),
                act_pages.get(page_no, {}),
                doc_exp_mods,
                doc_act_mods,
                veto,
                acc,
            )

        layout_eq, semantic_loss, unresolved, escalations, arbiter_calls, raw_invocations, swap_checks = (
            self._adjudicate_gray_zone(acc["gray"])
        )
        avg = lambda vals: round(sum(vals) / len(vals), 6) if vals else 1.0  # noqa: E731
        matched, crit, missing, topo = acc["matched"], acc["critical"], acc["missing"], acc["topology"]
        diagnostics = {
            "grits_top": avg(acc["grits_top"]),
            "grits_loc": avg(acc["grits_loc"]),
            "teds_struct": round(1.0 if not topo else max(0.0, 1.0 - 0.25 * len(topo)), 6),
            "cdm": round(matched / max(1, matched + len(crit) + len(missing)), 6),
            "isdr": avg(acc["isdr"]),
            "gsdr": avg(acc["gsdr"]),
            "page_set_iou": avg(acc["siou"]),
            "dag_independent_reorders": acc["dag_reorders"],
            "gray_zone_count": len(acc["gray"]),
        }
        return ComparisonReport(
            matched=matched,
            critical_mismatches=tuple(crit),
            missing_blocks=tuple(missing),
            extra_blocks=tuple(acc["extra"]),
            layout_equivalent=tuple(layout_eq),
            semantic_losses=tuple(semantic_loss),
            unresolved_gray_zone=tuple(unresolved),
            human_escalations=tuple(escalations),
            reading_order_violations=tuple(acc["ro"]),
            arbiter_calls=arbiter_calls,
            arbiter_raw_invocations=raw_invocations,
            swap_ab_checks=swap_checks,
            topology_diffs=tuple(topo),
            veto_vector=veto,
            diagnostics=diagnostics,
        )
