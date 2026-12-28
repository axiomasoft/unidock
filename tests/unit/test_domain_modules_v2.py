"""Comprehensive tests for DomainModule v2 contract, 4-layer ML stack, TZ v2, and procurement_reconcile."""

from __future__ import annotations

import json
import resource
import time
import unittest
from decimal import Decimal
from pathlib import Path

import jsonschema

from adapters.extensions import (
    CoverageAccountant,
    DomainBlock,
    DomainDocument,
    ProvDagBuilder,
    SchemaInductionCache,
    calibrate_domain_module_crc,
    classify_discrepancy,
    compute_dag_merkle_sha256,
    compute_k_schema,
    delexicalize_tokens,
)
from adapters.ocr.cascade.calibration import CalibrationObservation
from extensions.estimates import EstimateExtension
from extensions.estimates.engine.header_tree import build_header_tree
from extensions.estimates.engine.ml_stack import (
    CRF_7_STATES,
    CachedSchemaInducer,
    LightGbmColumnClassifier,
    OnnxTextEncoder,
    RowTypeViterbiCrf,
)
from extensions.procurement_reconcile import ProcurementReconcileExtension
from extensions.tz import TechnicalSpecExtension
from extensions.tz.engine.aho_dfa import AhoCorasickMatcher, UnicodeTableDfa
from extensions.tz.engine.gliner_grounded import (
    Gliner2Extractor,
    GroundedVerifier,
    classify_gost_stamp,
)

ROOT = Path(__file__).resolve().parents[2]


class DomainModulesV2Tests(unittest.TestCase):
    def test_contract_v2_schema_validates_envelope(self) -> None:
        schema = json.loads((ROOT / "schemas/domain-module/v2/contract.json").read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(schema)
        validator.check_schema(schema)

        dag_b = ProvDagBuilder(gate_epoch=2, agent="estimates_domain")
        dag_b.add_entity("est_1", kind="estimate", source_rev="rev_1", address={"part": "p1", "ref": "r1"})
        dag_b.add_derivation("src:1", "est_1", "primary_value", {"part": "p1", "ref": "r1"}, source_rev="rev_1")
        dag = dag_b.build()

        acc = CoverageAccountant(["p1:r1", "p1:r2", "p1:r3", "p1:r4"])
        acc.accept("p1:r1")
        acc.ignore("p1:r2", "layout_noise")
        acc.ignore("p1:r3", "layout_noise")
        acc.gap("p1:r4")
        cov = acc.finalize(compress=True)
        self.assertTrue(cov["balanced"])
        self.assertEqual(cov["missing_addresses"], [])
        self.assertEqual(cov["duplicate_addresses"], [])
        self.assertEqual(cov["foreign_addresses"], [])
        self.assertEqual(len(cov["explicitly_ignored"]), 1)

        ext = EstimateExtension()
        bundle = ext.model.model_bundle_manifest(
            feature_schema=["phi_triple", "is_duplicate_leaf"],
            label_space=list(CRF_7_STATES),
            rss_limit_mib=256,
            runtime_profile="offline_cpu_fallback",
        )
        disc = classify_discrepancy(
            "100.50",
            "100.00",
            tolerance=Decimal("0.01"),
            extraction_confidence="0.95",
            address={"part": "p1", "ref": "r1"},
        )
        self.assertEqual(disc["discrepancy_class"], "source_author_error")
        disc_unc = classify_discrepancy(
            "100.50",
            "100.00",
            tolerance=Decimal("0.01"),
            extraction_confidence="0.50",
            address={"part": "p1", "ref": "r1"},
        )
        self.assertEqual(disc_unc["discrepancy_class"], "extraction_uncertainty")

        envelope = {
            "contract_version": "domain-module/2",
            "allow_corpus_scan": False,
            "max_input_scope": "explicit_rev_list_only",
            "narrowing_only": True,
            "module": {
                "family": ext.descriptor.family,
                "version": ext.descriptor.version,
                "rules_version": ext.descriptor.rules_version,
                "result_schema": ext.descriptor.result_schema,
            },
            "model_bundle": bundle,
            "provenance_dag": dag,
            "decimal_context": {"prec": 256, "rounding": "ROUND_HALF_UP"},
            "coverage_accounting": cov,
            "discrepancies": [disc, disc_unc],
            "schema_cache_key": {
                "module_id": ext.descriptor.family,
                "schema_version": "2",
                "k_schema": "a" * 64,
            },
        }
        validator.validate(envelope)

    def test_prov_dag_cycle_and_merkle_and_25000_coverage_compression(self) -> None:
        dag_b = ProvDagBuilder(gate_epoch=1, agent="test_mod")
        dag_b.add_derivation("a", "b", "primary_value", {"p": 1})
        dag_b.add_derivation("b", "a", "modifier", {"p": 1})
        with self.assertRaisesRegex(ValueError, "prov_dag_cycle_detected"):
            dag_b.build()
        self.assertEqual(len(compute_dag_merkle_sha256([])), 64)

        # 500-page / 25,000-block document coverage compression check.
        addrs = [f"p{i // 50}:b{i}" for i in range(25_000)]
        acc = CoverageAccountant(addrs)
        for idx, addr in enumerate(addrs):
            if idx % 250 == 0:
                acc.accept(addr)
            elif idx == 24_999:
                acc.gap(addr)
            else:
                acc.ignore(addr, "boilerplate_footer")
        cov = acc.finalize(compress=True)
        self.assertTrue(cov["balanced"])
        self.assertEqual(cov["missing_addresses"], [])
        self.assertEqual(cov["duplicate_addresses"], [])
        self.assertEqual(cov["foreign_addresses"], [])
        self.assertEqual(cov["accepted_count"] + cov["ignored_count"] + cov["gap_count"], 25_000)
        self.assertLess(len(cov["explicitly_ignored"]), 250)

    def test_cluster_crc_calibration_and_family_isolation(self) -> None:
        obs = [
            CalibrationObservation(
                family_id=f"fam_{i}",
                score=0.95 if i % 2 == 0 else 0.4,
                loss=Decimal("0.0") if i % 2 == 0 else Decimal("1.0"),
            )
            for i in range(60)
        ]
        cert = calibrate_domain_module_crc(obs, modality="estimates", alpha=Decimal("0.05"))
        self.assertEqual(cert.method, "cluster_crc")
        self.assertEqual(cert.status, "active")

        leaked = calibrate_domain_module_crc(
            obs,
            modality="estimates",
            alpha=Decimal("0.05"),
            evaluation_family_ids={"fam_0"},
        )
        self.assertEqual(leaked.status, "fail_closed")
        self.assertFalse(leaked.cohort_isolated)

    def test_estimates_header_tree_ml_stack_cache_hit_and_perf(self) -> None:
        # Multi-tier header with colspan/rowspan and duplicate leaf text "Всего".
        table = {
            "rows": 3,
            "cols": 5,
            "cells": [
                {"row": 0, "col": 0, "rowspan": 2, "text": "№"},
                {"row": 0, "col": 1, "rowspan": 2, "text": "Наименование работ"},
                {"row": 0, "col": 2, "colspan": 2, "text": "Сметная стоимость в баз. ценах"},
                {"row": 0, "col": 4, "text": "Текущий уровень"},
                {"row": 1, "col": 2, "text": "Кол-во"},
                {"row": 1, "col": 3, "text": "Всего"},
                {"row": 1, "col": 4, "text": "Всего"},
                {"row": 2, "col": 0, "text": "1"},
                {"row": 2, "col": 1, "text": "Монтаж щита"},
                {"row": 2, "col": 2, "text": "2"},
                {"row": 2, "col": 3, "text": "200,00"},
                {"row": 2, "col": 4, "text": "500,00"},
            ],
        }
        tree = build_header_tree(table)
        self.assertEqual(tree.header_row_indices, (0, 1))
        leaves = tree.leaf_map()
        self.assertTrue(leaves[3].is_duplicate_leaf)
        self.assertTrue(leaves[4].is_duplicate_leaf)
        self.assertIn("баз. ценах", leaves[3].composite_label)

        # K_schema excludes numeric literals and doc IDs.
        k1 = compute_k_schema(
            ["№", "ООО Ромашка Д-101 2026", "Сумма"], ["index", "text", "numeric"], org_markers=["ромашка"]
        )
        k2 = compute_k_schema(
            ["№", "ООО Ромашка Д-999 2027", "Сумма"], ["index", "text", "numeric"], org_markers=["ромашка"]
        )
        self.assertEqual(k1, k2)
        self.assertIn("<ORG>", delexicalize_tokens("Ромашка 123", org_markers=["ромашка"]))

        def _current_rss_mib() -> float:
            proc_status = Path("/proc/self/status")
            if proc_status.is_file():
                for line in proc_status.read_text(encoding="utf-8").splitlines():
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1]) / 1024.0
            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0

        rss_before = _current_rss_mib()
        # 4-layer ML stack + Cache HIT < 0.1 ms + 7-class CRF Viterbi (500 x 7).
        enc = OnnxTextEncoder("deepvk/USER2-small")
        self.assertEqual(len(enc.encode("Стоимость, руб.")), 128)
        clf = LightGbmColumnClassifier({"qty": ["количество", "кол-во"], "total": ["стоимость", "всего"]}, enc)
        role, score = clf.predict_role("Стоимость работ", phi_triple_role="total", phi_triple_ratio=1.0)
        self.assertEqual(role, "total")
        self.assertGreater(score, 0.3)

        crf = RowTypeViterbiCrf()
        emissions = [[0.0, 0.0, 0.0, 2.0, 0.1, 0.0, 0.0] for _ in range(500)]
        t0 = time.perf_counter()
        seq = crf.decode(emissions)
        crf_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(len(seq), 500)
        self.assertLess(crf_ms, 150.0)

        # Cache refuses invalid Decimal mapping and caches valid one; HIT is sub-millisecond.
        cache = SchemaInductionCache()
        inducer = CachedSchemaInducer(cache)
        rows = [(0, {0: "2", 1: "50", 2: "100"})]
        bad_map, _, bad_hit = inducer.induce(
            ["a", "b", "c"],
            ["numeric", "numeric", "numeric"],
            ["qty", "price", "total"],
            rows,
            llm_callback=lambda _req: {0: "qty", 1: "total", 2: "price"},
        )
        self.assertIsNone(bad_map)
        self.assertFalse(bad_hit)
        self.assertEqual(len(cache), 0)

        calls = 0

        def ok_llm(req: dict) -> dict[int, str]:
            nonlocal calls
            calls += 1
            self.assertEqual(req["max_retries"], 0)
            return {0: "qty", 1: "price", 2: "total"}

        good_map, _, hit1 = inducer.induce(
            ["a", "b", "c"],
            ["numeric", "numeric", "numeric"],
            ["qty", "price", "total"],
            rows,
            llm_callback=ok_llm,
        )
        self.assertEqual(good_map, {0: "qty", 1: "price", 2: "total"})
        self.assertFalse(hit1)
        t_hit = time.perf_counter()
        for _ in range(100):
            cached_map, _, hit2 = inducer.induce(
                ["a", "b", "c"],
                ["numeric", "numeric", "numeric"],
                ["qty", "price", "total"],
                rows,
                llm_callback=ok_llm,
            )
            self.assertEqual(cached_map, good_map)
            self.assertTrue(hit2)
        avg_hit_ms = ((time.perf_counter() - t_hit) * 1000.0) / 100.0
        self.assertEqual(calls, 1)
        self.assertLess(avg_hit_ms, 0.1)

        # Label space > 18 rejected fail-closed.
        with self.assertRaisesRegex(ValueError, "schema_label_space_exceeded"):
            inducer.induce(["a"], ["text"], [f"L{i}" for i in range(19)], [])

        # Bounded memory growth and overall process RSS headroom under full-suite coverage runs.
        rss_after = _current_rss_mib()
        self.assertLessEqual(rss_after - rss_before, 32.0)
        self.assertLessEqual(rss_after, 512.0)

    def test_tz_aho_dfa_gliner_grounded_verifier_and_gost_stamps(self) -> None:
        lexicon = json.loads((ROOT / "extensions/tz/lexicon.json").read_text(encoding="utf-8"))
        dfa = UnicodeTableDfa.from_json_file(ROOT / "extensions/tz/lexer_fsm.json")

        matcher = AhoCorasickMatcher(lexicon["equipment_tokens"])
        hits = matcher.find_all("Поставить насос и частотный преобразователь.")
        self.assertGreaterEqual(len(hits), 2)

        spans = dfa.scan("Степень защиты IP54, давление 1,6 МПа")
        kinds = {s.kind for s in spans}
        self.assertIn("rating_token", kinds)
        self.assertIn("number_token", kinds)

        gliner = Gliner2Extractor(lexicon, dfa)
        extracted = gliner.extract("Шкаф управления IP65", lexicon["gliner_label_groups"])
        self.assertTrue(any(e.label == "equipment" and e.text.lower() == "шкаф" for e in extracted))
        self.assertTrue(any(e.label == "protection_rating" and e.text == "IP65" for e in extracted))
        with self.assertRaisesRegex(ValueError, "gliner_label_limit_exceeded"):
            gliner.extract("test", [[f"lbl_{i}" for i in range(13)]])

        # Grounded Verifier: valid quote passes, hallucinated quote rejected fail-closed.
        block_texts = {"b1": "Насос 15 кВт, корпус из стали. Насос 22 кВт."}
        ok_res = GroundedVerifier.verify_quote(
            {"verbatim_quote": "Насос 22 кВт", "occurrence_index": 0, "block_ref": "b1"},
            block_texts,
        )
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["verified_text"], "Насос 22 кВт")

        bad_res = GroundedVerifier.verify_quote(
            {"verbatim_quote": "Насос 99 кВт", "occurrence_index": 0, "block_ref": "b1"},
            block_texts,
        )
        self.assertFalse(bad_res["ok"])
        self.assertEqual(bad_res["reason"], "ungrounded_llm_reject")

        # GOST R 21.101-2026 (SPDS) and GOST 2.104-2023 (ESKD) stamps.
        blocks = (
            DomainBlock(
                "s_spds",
                page=1,
                role="stamp",
                text="Изм. Кол.уч. Лист № док. Стадия ГИП Н.контр. Утв.",
                address={"part": "p1", "ref": "s1"},
            ),
            DomainBlock(
                "s_eskd",
                page=2,
                role="stamp",
                text="Изм. Лист № докум. Т.контр. Лит. Масса Масштаб",
                address={"part": "p2", "ref": "s2"},
            ),
        )
        stamps = classify_gost_stamp(blocks, lexicon)
        self.assertEqual({s["stamp_kind"] for s in stamps}, {"gost_r_21_101_2026", "gost_2_104_2023"})

        # End-to-end TZ Grounded Verifier rejection wired into TechnicalSpecExtension.
        tz_doc = DomainDocument(
            doc_id="tz_ground",
            family_id="fam_tz_g",
            cohort="validation",
            blocks=(
                DomainBlock(
                    "b1", page=1, role="paragraph", text="Шкаф управления ВРУ", address={"part": "p1", "ref": "r1"}
                ),
            ),
        )
        tz_ext = TechnicalSpecExtension()
        res_bad = tz_ext.analyze(
            tz_doc,
            agent_resolver=lambda _esc: {
                "verbatim_quote": "ВЫДУМАННАЯ ЦИТАТА",
                "occurrence_index": 0,
                "block_ref": "b1",
                "parameters": {"power_kw": "999"},
            },
        )
        self.assertEqual(res_bad.stats["ungrounded_llm_rejects"], 1)
        self.assertTrue(any(g["reason"] == "ungrounded_llm_reject" for g in res_bad.gaps))
        self.assertEqual(res_bad.entities[0]["parameters"], {})

    def test_procurement_reconcile_matching_and_transitive_revocation(self) -> None:
        doc = DomainDocument(
            doc_id="pkg_reconcile",
            family_id="fam_rec",
            cohort="validation",
            blocks=(
                DomainBlock(
                    "lsr_1",
                    page=1,
                    role="row",
                    text="Монтаж шкафа управления ВРУ-1",
                    address={"part": "p1", "ref": "lsr_1"},
                    metadata={
                        "doc_type": "LSR",
                        "source_rev": "rev_LSR",
                        "item_id": "L1",
                        "unit": "шт",
                        "quantity": "2",
                        "amount": "20000.00",
                    },
                ),
                DomainBlock(
                    "tz_1",
                    page=2,
                    role="row",
                    text="Шкаф управления ВРУ-1 IP54",
                    address={"part": "p2", "ref": "tz_1"},
                    metadata={
                        "doc_type": "TZ",
                        "source_rev": "rev_TZ",
                        "item_id": "T1",
                        "unit": "шт",
                        "quantity": "2",
                        "amount": "20000.00",
                    },
                ),
                DomainBlock(
                    "vor_1",
                    page=3,
                    role="row",
                    text="Монтаж шкафа управления ВРУ-1",
                    address={"part": "p3", "ref": "vor_1"},
                    metadata={
                        "doc_type": "VOR",
                        "source_rev": "rev_VOR",
                        "item_id": "V1",
                        "unit": "шт",
                        "quantity": "2",
                        "amount": "19500.00",
                    },
                ),
                DomainBlock(
                    "ks2_1",
                    page=4,
                    role="row",
                    text="Монтаж шкафа управления ВРУ-1",
                    address={"part": "p4", "ref": "ks2_1"},
                    metadata={
                        "doc_type": "KS2",
                        "source_rev": "rev_KS2",
                        "item_id": "K2_1",
                        "unit": "шт",
                        "quantity": "2",
                        "amount": "20000.00",
                    },
                ),
                DomainBlock(
                    "ks3_1",
                    page=5,
                    role="row",
                    text="Монтаж шкафа управления ВРУ-1",
                    address={"part": "p5", "ref": "ks3_1"},
                    metadata={
                        "doc_type": "KS3",
                        "source_rev": "rev_KS3",
                        "item_id": "K3_1",
                        "unit": "шт",
                        "quantity": "2",
                        "amount": "20000.00",
                    },
                ),
                DomainBlock(
                    "kp_1",
                    page=6,
                    role="row",
                    text="Шкаф управления ВРУ-1",
                    address={"part": "p6", "ref": "kp_1"},
                    metadata={
                        "doc_type": "KP",
                        "source_rev": "rev_KP",
                        "item_id": "KP1",
                        "unit": "шт",
                        "quantity": "2",
                        "amount": "20000.00",
                    },
                ),
            ),
        )
        ext = ProcurementReconcileExtension()
        res = ext.analyze(doc)
        self.assertFalse(res.invalidated)
        self.assertGreaterEqual(res.stats["matches_found"], 4)
        self.assertTrue(res.coverage_accounting["balanced"])
        self.assertIsNotNone(res.provenance_dag)

        schema = json.loads((ROOT / "extensions/procurement_reconcile/schema.json").read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(schema)
        for ent in res.entities:
            validator.validate(ent)

        # Adversarial: revoking rev_TZ blocks the ENTIRE composite summary (zero partial output!).
        revoked_res = ext.analyze(doc, revoked_revs={"rev_TZ"}, gate_epoch=2)
        self.assertTrue(revoked_res.invalidated)
        self.assertEqual(revoked_res.entities, ())
        self.assertEqual(revoked_res.stats["matches_found"], 0)
        self.assertTrue(revoked_res.provenance_dag.get("wasInvalidatedBy"))
        self.assertTrue(revoked_res.coverage_accounting["balanced"])

        # D15 cohort guard on tune().
        with self.assertRaisesRegex(ValueError, "domain_cohort_leak"):
            ext.tune([{"family_id": "fam_leak", "cohort": "holdout"}], new_version="2.1.0")


if __name__ == "__main__":
    unittest.main()
