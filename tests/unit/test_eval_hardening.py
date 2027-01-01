"""Unit tests for mutations M1-M10, comparator meta-eval, 4-channel IAA, CR-StratPPI++, E-Process, gatekeeping, silver->gold, and passport."""

from __future__ import annotations

import copy
import json
import random
import unittest
from pathlib import Path

from ops.scratch import Scratch
from tools.eval.comparator import TwoLevelComparator
from tools.eval.comparator_meta import run_comparator_meta_eval
from tools.eval.emit_passport import (
    build_passport_payload,
    generate_ed25519_keypair,
    sign_passport,
    verify_passport,
)
from tools.eval.eprocess import betting_e_process
from tools.eval.gatekeeping import (
    benjamini_hochberg,
    e_holm,
    holm_bonferroni,
    two_level_gatekeeping,
)
from tools.eval.iaa import eval_alpha_decimal, evaluate_four_channel_iaa
from tools.eval.mutations import run_mutation_suite
from tools.eval.ppi import (
    NEYMAN_60_STRATA,
    NEYMAN_120_STRATA,
    active_statistical_inference,
    cluster_robust_strat_ppi_pp,
    evaluate_pilot_icc_rho,
    neyman_allocation,
)
from tools.eval.silver_to_gold import (
    SilverToGoldPipeline,
    audit_annotator_decoys,
    audit_pool_composition,
    build_blind_gold_record,
    inject_decoys,
    stratified_page_sample,
    validate_cross_family_silver,
)


class _WeakComparator(TwoLevelComparator):
    def compare(self, expected, actual):
        rep = super().compare(expected, actual)
        # Deliberately strip silent_swap_detector veto to verify FAIL-CLOSED mutation gate.
        veto = dict(rep.veto_vector)
        veto["silent_swap_detector"] = []
        from tools.eval.comparator import ComparisonReport

        return ComparisonReport(
            matched=rep.matched,
            critical_mismatches=(),
            veto_vector=veto,
        )


class EvalHardeningTests(unittest.TestCase):
    def test_mutations_10_of_10_and_fail_closed(self) -> None:
        res = run_mutation_suite()
        self.assertTrue(res["passed"], res)
        self.assertEqual(res["killed"], 10)
        self.assertEqual(res["total"], 10)
        self.assertEqual(res["score_label"], "10/10")
        self.assertFalse(res["fail_closed"])

        weak_res = run_mutation_suite(comparator=_WeakComparator())
        self.assertFalse(weak_res["passed"])
        self.assertTrue(weak_res["fail_closed"])
        self.assertLess(weak_res["killed"], 10)

    def test_comparator_meta_eval_50_pairs(self) -> None:
        rep = run_comparator_meta_eval()
        self.assertTrue(rep["passed"], rep)
        self.assertEqual(rep["pairs_total"], 50)
        self.assertEqual(rep["fnr_crit"], 0.0)
        self.assertGreaterEqual(rep["pc"], 0.95)
        self.assertGreaterEqual(rep["calm_rr"], 0.95)
        self.assertGreaterEqual(rep["alpha_gray"], 0.85)

    def test_four_channel_iaa_and_interval_trap(self) -> None:
        role = [{"family_id": f"f{i}", "ratings": [f"r{i % 4}", f"r{i % 4}"]} for i in range(40)]
        dec = [{"family_id": f"f{i}", "ratings": [f"{i + 1}.00", f"{i + 1},00"]} for i in range(40)]
        iou = [
            {
                "family_id": f"f{i}",
                "ratings": [
                    [(i % 5) * 100, (i // 5) * 80, (i % 5) * 100 + 80, (i // 5) * 80 + 50],
                    [(i % 5) * 100, (i // 5) * 80, (i % 5) * 100 + 79, (i // 5) * 80 + 50],
                ],
            }
            for i in range(40)
        ]
        struct = [
            {
                "family_id": f"f{i}",
                "ratings": [
                    {"rows": 2, "cols": 2, "cells": [{"row": 0, "col": 0, "rowspan": 1, "colspan": 1}]},
                    {"rows": 2, "cols": 2, "cells": [{"row": 0, "col": 0, "rowspan": 1, "colspan": 1}]},
                ],
            }
            for i in range(40)
        ]
        ok = evaluate_four_channel_iaa(
            {"role": role, "decimal": dec, "iou": iou, "struct": struct},
            n_boot=200,
        )
        self.assertTrue(ok["passes_all"], ok)

        # M10 trap: high interval alpha across wide range, but 10% discrete mismatches fail!
        trap_units = [
            {"family_id": f"t{i}", "ratings": [str((i + 1) * 10000), str((i + 1) * 10000 + (1 if i % 10 == 0 else 0))]}
            for i in range(60)
        ]
        trap_res = eval_alpha_decimal(trap_units, n_boot=200)
        self.assertGreater(trap_res["interval_alpha_diagnostic"], 0.999)
        self.assertFalse(trap_res["passes_gate"])
        self.assertTrue(trap_res["interval_alpha_trap_detected"])

    def test_ppi_neyman_pilot_and_active_inference(self) -> None:
        self.assertEqual(sum(NEYMAN_60_STRATA.values()), 60)
        self.assertEqual(sum(NEYMAN_120_STRATA.values()), 120)
        alloc = neyman_allocation({"a": 1.0, "b": 3.0}, 40, min_per_stratum=4)
        self.assertEqual(sum(alloc.values()), 40)
        self.assertGreater(alloc["b"], alloc["a"])

        rng = random.Random(123)  # noqa: S311  # deterministic test seed, non-crypto
        labeled = []
        unlabeled = []
        for s in ("s1", "s2"):
            for i in range(25):
                y = 0.5 + 0.4 * math_sin_proxy(i)
                f = y + rng.uniform(-0.03, 0.03)
                labeled.append({"family_id": f"{s}_l_{i}", "stratum": s, "y": y, "f": f})
            for i in range(80):
                f = 0.5 + 0.4 * math_sin_proxy(i + 100)
                unlabeled.append({"family_id": f"{s}_u_{i}", "stratum": s, "f": f})

        ppi = cluster_robust_strat_ppi_pp(labeled, unlabeled, seed=42)
        self.assertEqual(ppi["method_used"], "cluster_robust_strat_ppi_pp")
        self.assertGreater(ppi["variance_reduction_pct"], 50.0)

        # Reject naive i.i.d. flag.
        with self.assertRaisesRegex(ValueError, "naive_iid_ppi_forbidden"):
            cluster_robust_strat_ppi_pp(labeled, unlabeled, ignore_clusters=True)

        # Small stratum (< 15 families) switches automatically to Predict-Then-Debias Bootstrap.
        small_lab = [r for r in labeled if r["family_id"].endswith(("_0", "_1", "_2", "_3", "_4", "_5"))]
        small_res = cluster_robust_strat_ppi_pp(small_lab, unlabeled[:20], n_boot=200, seed=42)
        self.assertEqual(small_res["method_used"], "predict_then_debias_bootstrap")

        # Pilot ICC / rho check
        low_rho_pilot = [{"family_id": f"p{i}", "y": float(i % 2), "f": float((i // 2) % 2)} for i in range(20)]
        self.assertTrue(evaluate_pilot_icc_rho(low_rho_pilot)["expand_budget_to_100_120"])

        # Active Statistical Inference tau bounds [0.15, 0.25]
        active_recs = [
            {"family_id": f"af{i}", "f": 0.8, "y": 0.82 if i % 5 else 0.6, "propensity": 0.20, "selected": i % 2 == 0}
            for i in range(40)
        ]
        ai_res = active_statistical_inference(active_recs, tau=0.20)
        self.assertEqual(ai_res["n_families"], 40)
        with self.assertRaises(ValueError):
            active_statistical_inference(active_recs, tau=0.10)
        with self.assertRaises(ValueError):
            active_statistical_inference(active_recs, tau=0.30)

    def test_betting_eprocess_and_gatekeeping(self) -> None:
        clean = [{"family_id": f"c{i}", "critical_error": 0} for i in range(105)]
        ep = betting_e_process(clean, null_p=0.05, alpha=0.05)
        self.assertTrue(ep["rejected_h0"])
        self.assertIsNotNone(ep["stopping_family_index"])
        self.assertGreaterEqual(ep["stopping_family_index"], 75)
        self.assertLessEqual(ep["stopping_family_index"], 99)

        noisy = [{"family_id": f"n{i}", "critical_error": 1 if i % 8 == 0 else 0} for i in range(100)]
        ep_bad = betting_e_process(noisy, null_p=0.05, alpha=0.05)
        self.assertFalse(ep_bad["rejected_h0"])

        with self.assertRaisesRegex(ValueError, "duplicate_family_id"):
            betting_e_process([{"family_id": "dup", "critical_error": 0}, {"family_id": "dup", "critical_error": 0}])

        h = holm_bonferroni({"M2": 0.01, "M3": 0.02, "M4": 0.04}, alpha=0.05)
        self.assertTrue(h["all_rejected"])
        eh = e_holm({"M2": 70.0, "M3": 45.0, "M4": 25.0}, alpha=0.05)
        self.assertTrue(eh["all_rejected"])
        bh = benjamini_hochberg({"s1": 0.01, "s2": 0.03, "s3": 0.40}, q=0.05)
        self.assertTrue(bh["rejected"]["s1"])
        self.assertFalse(bh["rejected"]["s3"])

        locked = two_level_gatekeeping(
            primary_p={"M2": 0.01, "M3": 0.40},
            secondary_p={"s1": 0.001},
            alpha=0.05,
            q=0.05,
            gate_mode="all",
        )
        self.assertFalse(locked["secondary_unlocked"])
        self.assertTrue(locked["secondary"]["locked"])

    def test_silver_to_gold_blind_core_decoys_and_cross_family(self) -> None:
        rec = build_blind_gold_record(
            family_id="bf1",
            annotator_a="ann_1",
            annotator_b="ann_2",
            payload_a={"val": "10"},
            payload_b={"val": "11"},
            arbitrator_c="arb_3",
            arbitrated_payload={"val": "10"},
        )
        self.assertTrue(rec.disagreed)
        self.assertEqual(rec.status, "silver")
        with self.assertRaises(ValueError):
            build_blind_gold_record(
                family_id="bf2", annotator_a="a", annotator_b="b", payload_a={}, payload_b={}, vlm_hints_used=True
            )
        with self.assertRaises(ValueError):
            build_blind_gold_record(
                family_id="bf3", annotator_a="a", annotator_b="b", payload_a={}, payload_b={}, timer_disabled=False
            )

        sample = stratified_page_sample(500, 20, seed=7)
        self.assertEqual(len(sample), 20)
        self.assertTrue(all(0.0 < s["inclusion_prob"] <= 1.0 for s in sample))

        with self.assertRaisesRegex(ValueError, "cross_family_silver_violation"):
            validate_cross_family_silver("neon-v1", "neon-v1", generator_mode="vlm")
        validate_cross_family_silver("neon-v1", "other-v2", generator_mode="vlm")
        validate_cross_family_silver("det", "det", generator_mode="deterministic_ensemble")

        tasks = [{"task_id": f"t{i}"} for i in range(50)]
        mixed, decoy_ids = inject_decoys(tasks, fraction=0.08, seed=9)
        self.assertEqual(len(mixed), len(tasks) + len(decoy_ids))
        bad_audit = audit_annotator_decoys("ann_bad", decoy_ids, list(decoy_ids)[:1])
        self.assertTrue(bad_audit["batch_rejected"])
        good_audit = audit_annotator_decoys("ann_good", decoy_ids, decoy_ids)
        self.assertFalse(good_audit["batch_rejected"])

        comp_ok = audit_pool_composition(
            [f"b{i}" for i in range(60)],
            [f"s{i}" for i in range(160)],
            decoy_audits=[good_audit],
            dev_families=["dev_1"],
        )
        self.assertTrue(comp_ok["ok"], comp_ok)
        comp_bad = audit_pool_composition(
            [f"b{i}" for i in range(60)],
            [f"s{i}" for i in range(160)],
            decoy_audits=[bad_audit],
        )
        self.assertFalse(comp_bad["ok"])

        # author_error_in_source=True must NOT raise discrepancy in audit_table_decimals
        pipe = SilverToGoldPipeline()
        sil = pipe.build_silver(
            snapshot_id="ae1",
            source_sha="a" * 64,
            family_id="fam_ae",
            cohort="holdout",
            pages=[
                {
                    "page": 1,
                    "width_mpt": 100,
                    "height_mpt": 100,
                    "blocks": [
                        {
                            "block_id": "b1",
                            "role": "paragraph",
                            "bbox": [0, 0, 50, 50],
                            "text": "25",
                            "visibility": "visible",
                            "criticality": "critical",
                            "numeric_checks": [
                                {"kind": "product", "a": "3", "b": "8", "total": "25", "author_error_in_source": True}
                            ],
                        }
                    ],
                }
            ],
        )
        checked = pipe.promote(sil)
        self.assertEqual(checked["status"], "silver")
        self.assertEqual(checked["provenance"]["auto_audit"], "clean")
        self.assertFalse(checked["provenance"]["human_verified"])

    def test_passport_emit_sign_verify_and_tamper_rejection(self) -> None:
        priv, pub = generate_ed25519_keypair()
        verdict = {
            "schema": "d15-acceptance-verdict/1",
            "admitted": True,
            "stops": [],
            "strata": dict(NEYMAN_60_STRATA),
        }
        payload = build_passport_payload(
            verdict,
            mutation_report=run_mutation_suite(),
            meta_eval_report=run_comparator_meta_eval(),
        )
        signed = sign_passport(payload, private_key_pem=priv)
        with Scratch() as tmp:
            p_path = Path(tmp) / "passport.json"
            p_path.write_text(json.dumps(signed), encoding="utf-8")
            loaded = json.loads(p_path.read_text(encoding="utf-8"))
            self.assertTrue(verify_passport(loaded, public_key_pem=pub)["ok"])

            tampered = copy.deepcopy(loaded)
            tampered["admitted"] = False
            self.assertFalse(verify_passport(tampered, public_key_pem=pub)["ok"])

            _, other_pub = generate_ed25519_keypair()
            self.assertFalse(verify_passport(loaded, public_key_pem=other_pub)["ok"])


def math_sin_proxy(i: int) -> float:
    import math

    return math.sin(i * 0.7)


if __name__ == "__main__":
    unittest.main()
