"""Unit tests for 18.6 (alignment/LiteRT/offload) and 18.7 (critic/drift/modifiers/DAG/GPU)."""

import unittest

from PIL import Image

from adapters.common.alignment import align_versions, box_iou, io_new, set_iou
from adapters.ocr.cascade.cascade import CascadePolicy, CascadeRouter, CascadeScheme
from adapters.ocr.cascade.confidence import cell_confidence
from adapters.ocr.cascade.critic import (
    audit_table_arithmetic,
    check_percentage,
    check_product,
    check_sum,
    parse_decimal,
)
from adapters.ocr.engines.registry import (
    DeepSeekGpuEngine,
    EngineRequest,
    MultiTaskCriticV2Engine,
    default_registry,
    parse_vlm_response,
)
from adapters.ocr.pipeline.document import (
    attach_modifiers_to_pages,
    collect_global_modifiers,
    detect_table_drift,
    hamming_distance,
    row_signature,
)
from adapters.ocr.pipeline.incremental import IncrementalDag
from tools.learning.offload import OffloadMetrics, evaluate_offloading, validate_training_cohort


class AlignmentAndOffloadTests(unittest.TestCase):
    def test_box_metrics_and_fs_link_mapping(self):
        old_box = (0, 0, 100, 20)
        new_left = (0, 0, 50, 20)
        new_right = (50, 0, 100, 20)
        self.assertAlmostEqual(box_iou(old_box, new_left), 0.5)
        self.assertAlmostEqual(io_new(old_box, new_left), 1.0)
        self.assertAlmostEqual(set_iou([old_box], [new_left, new_right]), 1.0)

        # 1:1 link, 1:2 split and 2:1 merge
        old_recs = [
            {"kind": "cell", "ref": "o1", "box": [0, 0, 100, 20]},
            {"kind": "cell", "ref": "o2", "box": [0, 40, 100, 60]},
            {"kind": "cell", "ref": "o3a", "box": [0, 80, 50, 100]},
            {"kind": "cell", "ref": "o3b", "box": [50, 80, 100, 100]},
        ]
        new_recs = [
            {"kind": "cell", "ref": "n1", "box": [0, 0, 100, 20]},
            {"kind": "cell", "ref": "n2a", "box": [0, 40, 50, 60]},
            {"kind": "cell", "ref": "n2b", "box": [50, 40, 100, 60]},
            {"kind": "cell", "ref": "n3", "box": [0, 80, 100, 100]},
        ]
        res = align_versions(old_recs, new_recs, src_snap="s1", dst_snap="s2")
        rels = {(link.a, link.b): link.relation for link in res.links}
        self.assertEqual(rels[("o1", "n1")], "alignment_link")
        self.assertEqual(rels[("o2", "n2a")], "alignment_split")
        self.assertEqual(rels[("o2", "n2b")], "alignment_split")
        self.assertEqual(rels[("o3a", "n3")], "alignment_merge")
        self.assertEqual(rels[("o3b", "n3")], "alignment_merge")
        row = res.links[0].to_fs_link_row()
        self.assertEqual(set(row), {"src", "a", "dst", "b", "relation", "method", "certainty"})
        self.assertEqual(len(row["method"]), 64)
        self.assertTrue(0.0 <= row["certainty"] <= 1.0)
        self.assertEqual(res.unmatched_old, ())
        self.assertEqual(res.unmatched_new, ())

    def test_multitask_critic_v2_integrates_with_cascade_router(self):
        img = Image.new("RGB", (200, 200), "white")
        recs = [
            {"kind": "region", "status": "OK", "gaps": []},
            {"kind": "word", "profile": "prepared", "text": "100,50", "confidence": "98"},
            {
                "kind": "cell",
                "rows": [0, 1],
                "columns": [0, 1],
                "box": [10, 10, 100, 50],
                "readings": {"prepared": {"words": [2], "text": "100,50"}},
                "conflict": False,
            },
        ]
        reg = default_registry(critic_scorer=lambda req: {"score": 0.35, "gaps": ["comma_suspect"]})
        router = CascadeRouter()
        report = router.route_page(
            recs,
            page_image=img,
            policy=CascadePolicy(scheme=CascadeScheme.CPU_HYBRID_AGENT, agent_grant=True, threshold=0.85),
            registry=reg,
            address_base={"page": 1, "source_sha": "b" * 64},
        )
        self.assertEqual(report.decisions[0].action, "escalate_agent")
        self.assertLessEqual(report.decisions[0].confidence, 0.35)

        unloaded = MultiTaskCriticV2Engine()
        res = unloaded.run(EngineRequest("x", 1, None, 300, None, img))
        self.assertEqual(res.status, "ENGINE_UNAVAILABLE")

    def test_offloading_cohort_guard_and_metrics(self):
        counts = validate_training_cohort(
            [
                {"family": "fam1", "cohort": "synthetic"},
                {"family": "fam2", "cohort": "development"},
            ]
        )
        self.assertEqual(counts, {"synthetic": 1, "development": 1})
        for bad in ("regression", "evaluation", "unknown"):
            with self.assertRaisesRegex(ValueError, "cohort_leak"):
                validate_training_cohort([{"family": "d15", "cohort": bad}])

        base = OffloadMetrics(total_targets=100, correct_pairs=42, wrong_address=0, escalations=40)
        tuned = OffloadMetrics(total_targets=100, correct_pairs=55, wrong_address=0, escalations=18)
        ev = evaluate_offloading(base, tuned)
        self.assertTrue(ev["admitted"])
        self.assertAlmostEqual(ev["offload_reduction_pp"], 22.0)

        bad_tuned = OffloadMetrics(total_targets=100, correct_pairs=70, wrong_address=1, escalations=5)
        self.assertFalse(evaluate_offloading(base, bad_tuned)["admitted"])


class CriticDocumentDagGpuTests(unittest.TestCase):
    def test_decimal_critic_zeros_confidence_on_mismatch(self):
        self.assertEqual(str(parse_decimal("1\u00a0234,50")), "1234.50")
        self.assertIsNone(parse_decimal("1.021"))
        self.assertEqual(check_product("3", "8", "24"), "exact")
        self.assertEqual(check_product("3", "8", "25"), "mismatch")
        self.assertEqual(check_sum(["10,10", "20,20"], "30,30"), "exact")
        self.assertEqual(check_percentage("1000", "20%", "200"), "exact")

        report = audit_table_arithmetic(
            {0: "3", 1: "8", 2: "25", 3: "10,00", 4: "5,00", 5: "15,00"},
            products=[(0, 1, 2)],
            horizontal_sums=[([3, 4], 5)],
        )
        self.assertEqual((report.checked, report.consistent, report.mismatch), (2, 1, 1))
        self.assertEqual(report.cell_status[2], "mismatch")
        self.assertEqual(report.cell_status[5], "exact")

        cs = cell_confidence(
            {"readings": {"prepared": {"text": "25"}}},
            [99.0],
            arithmetic_status=report.cell_status[2],
        )
        self.assertEqual(cs.score, 0.0)
        self.assertIn("arithmetic_mismatch", cs.signals)

    def test_extreme_decimal_quantize_overflow_returns_mismatch(self):
        from decimal import Decimal

        from adapters.ocr.cascade.critic import _matches_quantized
        from adapters.ocr.detection import ruled

        huge_a = "9" * 60
        huge_b = "9" * 60
        tiny_q = "0." + "0" * 180 + "1"
        self.assertEqual(_matches_quantized(Decimal(huge_a) * Decimal(huge_b), Decimal(tiny_q)), "mismatch")
        self.assertEqual(check_product(huge_a, huge_b, tiny_q), "unparsed")
        self.assertEqual(check_product("9" * 75, "9" * 75, "0." + "0" * 70 + "1"), "mismatch")
        self.assertEqual(check_sum(["9" * 75, "9" * 75], "0." + "0" * 70 + "1"), "mismatch")
        self.assertEqual(check_percentage("9" * 75, "50%", "0." + "0" * 70 + "1"), "mismatch")

        cells = [
            {
                "rows": [0, 1],
                "columns": [0, 1],
                "conflict": False,
                "readings": {"prepared": {"value": huge_a, "unit": None}},
            },
            {
                "rows": [0, 1],
                "columns": [1, 2],
                "conflict": False,
                "readings": {"prepared": {"value": huge_b, "unit": None}},
            },
            {
                "rows": [0, 1],
                "columns": [2, 3],
                "conflict": False,
                "readings": {"prepared": {"value": tiny_q, "unit": None}},
            },
        ]
        checks = ruled.products(cells)
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0]["status"], "mismatch")

    def test_hamming_drift_and_two_pass_modifiers(self):
        import re as _re

        self.assertEqual(row_signature(["1", "Монтаж", "шт", "2,50"]), ("index", "text", "text", "decimal"))
        self.assertEqual(
            row_signature(["1", "Монтаж", "шт", "2,50"], unit=_re.compile(r"(?:%|шт\.?|кг|м[²³23]?)", _re.I)),
            ("index", "text", "unit", "decimal"),
        )
        self.assertAlmostEqual(hamming_distance(("index", "text"), ("index", "decimal")), 0.5)
        rows = [
            ["1", "Работа А", "шт", "10,00"],
            ["2", "Работа Б", "шт", "20,00"],
            ["3", "Работа В", "шт", "30,00"],
            ["Итого по разделу", "", ""],
        ]
        alerts = detect_table_drift(rows, baseline_rows=3, threshold=0.45)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].row_index, 3)
        self.assertEqual(alerts[0].reason, "column_count_shift")

        pages = [
            {"page": 1, "text": "Позиция 1\n100,00"},
            {"page": 2, "text": "Примечание: все цены указаны в тыс. руб., без НДС.\n* действует коэффициент 1,15"},
        ]
        from adapters.ocr.pipeline.document import ModifierRules

        rules = ModifierRules(
            scale=(
                (_re.compile(r"млн\.?\s*руб\.?", _re.I), 1_000_000, "млн. руб."),
                (_re.compile(r"тыс\.?\s*руб\.?", _re.I), 1_000, "тыс. руб."),
            ),
            vat=((_re.compile(r"без\s+ндс", _re.I), "vat_excluded"),),
            currency=((_re.compile(r"(?:руб\.?|₽|RUB)", _re.I), "RUB"),),
            footnote=_re.compile(r"^\s*(?:[*†‡]+|примечани[ея]\s*[:.]|\(\d+\))\s*.+", _re.I),
        )
        mods = collect_global_modifiers(pages, rules=rules)
        self.assertEqual(mods.scale_multiplier, 1000)
        self.assertEqual(mods.vat_mode, "vat_excluded")
        self.assertEqual(mods.currency, "RUB")
        self.assertEqual(len(mods.footnotes), 2)
        enriched = attach_modifiers_to_pages(pages, mods)
        self.assertEqual(enriched[0]["global_modifiers"]["scale_multiplier"], 1000)
        self.assertNotIn("global_modifiers", pages[0])

    def test_incremental_dag_early_cutoff(self):
        calls = []

        def compute(nid, deps):
            calls.append(nid)
            if nid == "p1":
                return {"sum": 100}
            if nid == "p2":
                # Even if input SHA changes, semantic output stays identical -> early cutoff!
                return {"sum": 200}
            return {"total": deps["p1"]["sum"] + deps["p2"]["sum"]}

        deps = {"total": ("p1", "p2")}
        dag = IncrementalDag()
        r1 = dag.recompute({"p1": "sha1", "p2": "sha2"}, compute, deps)
        self.assertEqual(set(r1.recomputed), {"p1", "p2", "total"})

        calls.clear()
        dag2 = IncrementalDag(r1.nodes)
        r2 = dag2.recompute({"p1": "sha1", "p2": "sha2_cosmetic_change"}, compute, deps)
        self.assertEqual(r2.reused, ("p1", "total"))
        self.assertEqual(r2.recomputed, ("p2",))
        self.assertEqual(r2.cutoff, ("p2",))
        self.assertEqual(calls, ["p2"])

    def test_deepseek_gpu_engine_opt_in_and_fallback(self):
        img = Image.new("RGB", (64, 64), "white")
        eng = DeepSeekGpuEngine(gpu_available=False, endpoint="http://127.0.0.1:9/v1/ocr")
        self.assertEqual(eng.max_retries, 0)
        res = eng.run(EngineRequest("s", 1, None, 300, None, img))
        self.assertEqual(res.status, "GPU_UNAVAILABLE")

        status, obs, conf, gaps = parse_vlm_response(
            {"status": "OK", "observations": [{"text": "12,34"}], "confidence": 0.94, "gaps": []}
        )
        self.assertEqual((status, len(obs), conf, gaps), ("OK", 1, 0.94, ()))

        eng_bad_url = DeepSeekGpuEngine(gpu_available=True, endpoint="ftp://invalid/x")
        res_bad = eng_bad_url.run(EngineRequest("s", 1, None, 300, None, img))
        self.assertEqual(res_bad.status, "GPU_UNAVAILABLE")
        self.assertIn("gpu_unavailable", res_bad.gaps)


if __name__ == "__main__":
    unittest.main()
