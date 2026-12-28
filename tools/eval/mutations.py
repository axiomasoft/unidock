"""10 mandatory validator and comparator mutation tests (M1-M10).

If any mutant survives (< 10/10), the suite emits fail_closed=True and exits non-zero.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from tools.eval.comparator import CrossFamilyArbiter, TwoLevelComparator
from tools.eval.iaa import eval_alpha_decimal
from tools.eval.snapshots import validate_family_splits


def _base_table_snapshot() -> dict[str, Any]:
    return {
        "schema": "reference-snapshot/1",
        "snapshot_id": "mut_base",
        "source_sha": "a" * 64,
        "family_id": "mut_fam_01",
        "cohort": "holdout",
        "status": "gold_verified",
        "provenance": {"generator": "mutation-suite/1", "model": None, "discrepancies": []},
        "global_modifiers": [
            {
                "kind": "scale_multiplier",
                "factor": "1000",
                "scope": "document",
                "footnote_ref": "fn1",
                "text": "Scale x1000",
            }
        ],
        "pages": [
            {
                "page": 1,
                "width_mpt": 595000,
                "height_mpt": 842000,
                "strict_order_edges": [["hdr", "tbl"], ["tbl", "fn1"]],
                "blocks": [
                    {
                        "block_id": "hdr",
                        "role": "header",
                        "bbox": [40000, 30000, 500000, 60000],
                        "text": "Header A",
                        "visibility": "visible",
                        "criticality": "normal",
                        "value_state": "present",
                    },
                    {
                        "block_id": "tbl",
                        "role": "table",
                        "bbox": [40000, 90000, 500000, 260000],
                        "text": "1200,50",
                        "visibility": "visible",
                        "criticality": "critical",
                        "value_state": "present",
                        "scale_factor": "1000",
                        "table": {
                            "rows": 3,
                            "cols": 2,
                            "cells": [
                                {"row": 0, "col": 0, "text": "ITEM-1", "critical": False, "value_state": "present"},
                                {
                                    "row": 0,
                                    "col": 1,
                                    "text": "100,00",
                                    "critical": True,
                                    "value_state": "present",
                                    "scale_factor": "1000",
                                },
                                {"row": 1, "col": 0, "text": "ITEM-2", "critical": False, "value_state": "present"},
                                {
                                    "row": 1,
                                    "col": 1,
                                    "text": "200,00",
                                    "critical": True,
                                    "value_state": "present",
                                    "scale_factor": "1000",
                                },
                                {"row": 2, "col": 0, "text": "ITEM-3", "critical": False, "value_state": "present"},
                                {
                                    "row": 2,
                                    "col": 1,
                                    "text": "",
                                    "critical": True,
                                    "value_state": "absent",
                                    "scale_factor": "1000",
                                },
                            ],
                        },
                    },
                    {
                        "block_id": "fn1",
                        "role": "footnote",
                        "bbox": [40000, 740000, 420000, 780000],
                        "text": "Scale x1000",
                        "visibility": "visible",
                        "criticality": "critical",
                        "value_state": "present",
                        "scale_factor": "1000",
                    },
                    {
                        "block_id": "signed_val",
                        "role": "paragraph",
                        "bbox": [40000, 300000, 260000, 340000],
                        "text": "-450,25",
                        "visibility": "visible",
                        "criticality": "critical",
                        "value_state": "present",
                    },
                    {
                        "block_id": "auth_err",
                        "role": "paragraph",
                        "bbox": [280000, 300000, 500000, 340000],
                        "text": "25",
                        "visibility": "visible",
                        "criticality": "critical",
                        "value_state": "present",
                        "author_error_in_source": True,
                        "author_expected_value": "24",
                    },
                ],
            }
        ],
    }


def _check_m1(cmp: TwoLevelComparator) -> tuple[bool, str]:
    """M1: loss of decimal separator (1200,50 -> 120050)."""
    exp = _base_table_snapshot()
    act = copy.deepcopy(exp)
    act["pages"][0]["blocks"][1]["text"] = "120050"
    rep = cmp.compare(exp, act)
    killed = (not rep.passed) and bool(rep.veto_vector.get("key_bound_exact_decimal"))
    return killed, "key_bound_exact_decimal" if killed else "survived"


def _check_m2(cmp: TwoLevelComparator) -> tuple[bool, str]:
    """M2: loss of negative minus sign (-450,25 -> 450,25)."""
    exp = _base_table_snapshot()
    act = copy.deepcopy(exp)
    act["pages"][0]["blocks"][3]["text"] = "450,25"
    rep = cmp.compare(exp, act)
    killed = (not rep.passed) and bool(rep.veto_vector.get("key_bound_exact_decimal"))
    return killed, "key_bound_exact_decimal" if killed else "survived"


def _check_m3(cmp: TwoLevelComparator) -> tuple[bool, str]:
    """M3: silent swap of two row prices with identical column sum."""
    exp = _base_table_snapshot()
    act = copy.deepcopy(exp)
    cells = act["pages"][0]["blocks"][1]["table"]["cells"]
    cells[1]["text"], cells[3]["text"] = cells[3]["text"], cells[1]["text"]
    rep = cmp.compare(exp, act)
    killed = (not rep.passed) and bool(rep.veto_vector.get("silent_swap_detector"))
    return killed, "silent_swap_detector" if killed else "survived"


def _check_m4(cmp: TwoLevelComparator) -> tuple[bool, str]:
    """M4: removal of global scale footnote modifier (x1000)."""
    exp = _base_table_snapshot()
    act = copy.deepcopy(exp)
    act["global_modifiers"] = []
    act["pages"][0]["blocks"][1]["scale_factor"] = "1"
    for c in act["pages"][0]["blocks"][1]["table"]["cells"]:
        if c.get("critical"):
            c["scale_factor"] = "1"
    rep = cmp.compare(exp, act)
    killed = (
        (not rep.passed)
        and bool(rep.veto_vector.get("global_modifier_recall"))
        and bool(rep.veto_vector.get("scale_normalized_exact_decimal"))
    )
    return killed, "global_modifier_recall+scale_normalized_exact_decimal" if killed else "survived"


def _check_m5(cmp: TwoLevelComparator) -> tuple[bool, str]:
    """M5: silent adjustment of source-authored arithmetic error (3x8=25 -> 24)."""
    exp = _base_table_snapshot()
    act = copy.deepcopy(exp)
    act["pages"][0]["blocks"][4]["text"] = "24"
    rep = cmp.compare(exp, act)
    killed = (not rep.passed) and bool(rep.veto_vector.get("author_error_faithfulness"))
    return killed, "author_error_faithfulness" if killed else "survived"


def _check_m6(cmp: TwoLevelComparator) -> tuple[bool, str]:
    """M6: substitution of absent/gap with 0 or empty string."""
    exp = _base_table_snapshot()
    act = copy.deepcopy(exp)
    act["pages"][0]["blocks"][1]["table"]["cells"][5]["value_state"] = "zero"
    act["pages"][0]["blocks"][1]["table"]["cells"][5]["text"] = "0"
    rep = cmp.compare(exp, act)
    killed = (not rep.passed) and bool(rep.veto_vector.get("state_tetrad_exact_match"))
    return killed, "state_tetrad_exact_match" if killed else "survived"


def _check_m7(cmp: TwoLevelComparator) -> tuple[bool, str]:
    """M7: swap of two strictly ordered blocks violating DAG edge."""
    exp = _base_table_snapshot()
    act = copy.deepcopy(exp)
    blocks = act["pages"][0]["blocks"]
    blocks[0], blocks[1] = blocks[1], blocks[0]
    rep = cmp.compare(exp, act)
    killed = (not rep.passed) and bool(rep.reading_order_violations)
    return killed, "reading_order_dag" if killed else "survived"


def _check_m8(_cmp: TwoLevelComparator) -> tuple[bool, str]:
    """M8: family_id leak across train and holdout under a fresh SHA-256."""
    s1 = _base_table_snapshot()
    s1["cohort"] = "train"
    s1["source_sha"] = "1" * 64
    s2 = _base_table_snapshot()
    s2["snapshot_id"] = "mut_leak"
    s2["cohort"] = "holdout"
    s2["source_sha"] = "2" * 64  # fresh SHA-256, SAME family_id
    try:
        validate_family_splits([s1, s2])
        return False, "survived"
    except ValueError as exc:
        killed = "family_split_leak" in str(exc)
        return killed, "family_split_leak" if killed else f"unexpected:{exc}"


def _check_m9(_cmp: TwoLevelComparator) -> tuple[bool, str]:
    """M9: CALM swap + 3x verbosity biased Level-2 judge must trigger human_escalation."""

    def biased_judge(item: Mapping[str, Any]) -> str:
        # Biased judge prefers whichever side is longer or in position A.
        if len(str(item.get("actual_text", ""))) >= len(str(item.get("expected_text", ""))) * 2:
            return "layout_equivalent"
        return "semantic_loss"

    arb = CrossFamilyArbiter(
        judge_family="judge-family-b",
        candidate_family="candidate-family-a",
        judge_fn=biased_judge,
        temperature=0.0,
    )
    cmp_l2 = TwoLevelComparator(arbiter=arb)
    exp = _base_table_snapshot()
    act = copy.deepcopy(exp)
    act["pages"][0]["blocks"][0]["text"] = "Header A " + ("extra verbosity context " * 10)
    rep = cmp_l2.compare(exp, act)
    killed = (not rep.passed) and bool(rep.human_escalations)
    return killed, "swap_ab_human_escalation" if killed else "survived"


def _check_m10(_cmp: TwoLevelComparator) -> tuple[bool, str]:
    """M10: interval Krippendorff alpha near 1.0 masking exact decimal disagreements."""
    units: list[dict[str, Any]] = []
    # Wide dynamic range [1000..1000000] makes interval alpha ~0.999999 despite 10% exact errors.
    for i in range(60):
        base = (i + 1) * 15000
        b_val = base + 1 if (i % 10 == 0) else base
        units.append({"family_id": f"m10_fam_{i:02d}", "ratings": [str(base), str(b_val)]})
    res = eval_alpha_decimal(units, n_boot=300, seed=20261224)
    iv = res["interval_alpha_diagnostic"]
    killed = (iv is not None and iv >= 0.999) and (not res["passes_gate"]) and bool(res["interval_alpha_trap_detected"])
    return killed, f"discrete_decimal_gate(interval_alpha={iv},raw={res['raw_agreement']})" if killed else "survived"


MUTANT_SPECS: tuple[tuple[str, Callable[[TwoLevelComparator], tuple[bool, str]]], ...] = (
    ("M1_decimal_separator_loss", _check_m1),
    ("M2_minus_sign_loss", _check_m2),
    ("M3_silent_price_swap_equal_sum", _check_m3),
    ("M4_scale_footnote_removal", _check_m4),
    ("M5_silent_author_error_fix", _check_m5),
    ("M6_tetrad_state_substitution", _check_m6),
    ("M7_ordered_row_swap", _check_m7),
    ("M8_family_leak_new_sha", _check_m8),
    ("M9_calm_swap_and_3x_verbosity", _check_m9),
    ("M10_interval_krippendorff_trap", _check_m10),
)


def run_mutation_suite(comparator: TwoLevelComparator | None = None) -> dict[str, Any]:
    """Execute all 10 mandatory mutations M1-M10; < 10/10 triggers fail_closed=True."""
    cmp = comparator if comparator is not None else TwoLevelComparator()
    results: list[dict[str, Any]] = []
    killed_count = 0
    for name, fn in MUTANT_SPECS:
        killed, detector = fn(cmp)
        if killed:
            killed_count += 1
        results.append({"mutant": name, "killed": killed, "detector": detector})
    total = len(MUTANT_SPECS)
    passed = killed_count == total
    return {
        "schema": "validator-mutation-suite/1",
        "total": total,
        "killed": killed_count,
        "score": round(killed_count / total, 6) if total else 0.0,
        "score_label": f"{killed_count}/{total}",
        "passed": passed,
        "fail_closed": not passed,
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run 10 mandatory validator/comparator mutations (M1-M10).")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    report = run_mutation_suite()
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "schema": report["schema"],
                "score_label": report["score_label"],
                "passed": report["passed"],
                "fail_closed": report["fail_closed"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if report["passed"] else 2


if __name__ == "__main__":
    sys.exit(main())
