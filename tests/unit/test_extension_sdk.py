"""Tests for BaseDomainModule SDK, ExecutionContext, TuneOptions, seed.sql, Merkle parity, and honest backends."""

from __future__ import annotations

import json
import unittest
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import jsonschema

from adapters.extensions import (
    BaseDomainModule,
    DomainBlock,
    DomainDocument,
    DomainModuleDescriptor,
    DomainOrchestrator,
    ExecutionContext,
    LinearMultiClassHead,
    NumericObservation,
    OnnxTextEncoder,
    ProvEdge,
    TuneOptions,
    WorkContext,
    compute_dag_merkle_sha256,
    discover_arithmetic_triples,
    generate_seed_sql,
    tokenize_unigrams_bigrams,
    verify_seed_sql,
)
from extensions.estimates import EstimateExtension
from extensions.estimates.engine.ml_stack import LightGbmColumnClassifier
from extensions.estimates.parsers.xsd_registry import verify_xsd_registry
from extensions.estimates.verification.taxes import verify_tax_totals
from extensions.procurement_reconcile import ProcurementReconcileExtension
from extensions.procurement_reconcile.engine.matcher import _numeric_overlap
from extensions.tz import TechnicalSpecExtension
from ops.scratch import Scratch

ROOT = Path(__file__).resolve().parents[2]


class _SampleCustomExtension(BaseDomainModule):
    """Minimal <35-line extension proving BaseDomainModule handles all boilerplate automatically."""

    def __init__(self, *, emit_invalid: bool = False) -> None:
        self._emit_invalid = emit_invalid
        self.updated_count = 0
        super().__init__(
            DomainModuleDescriptor(
                family="sample_custom_domain",
                version="1",
                rules_version="sample_custom_v1",
                result_schema="sample_custom_result_v1",
                narrowing_only=True,
            ),
            default_weights={"keywords": ["widget"]},
            schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["label", "page"],
                "properties": {
                    "label": {"type": "string", "minLength": 1},
                    "page": {"type": "integer", "minimum": 1},
                },
            },
        )

    def extract(self, document: DomainDocument, work: WorkContext) -> None:
        kws = tuple(str(k).casefold() for k in self.model.weights.get("keywords", ()))
        for block, bkey in work.iter_visible_blocks():
            if any(k in block.text.casefold() for k in kws):
                entity = {"label": "" if self._emit_invalid else block.text.strip(), "page": block.page}
                work.accept_block(
                    bkey, entity, entity_id=f"custom:{block.block_id}", kind="widget", address=block.address
                )
        work.stats["matched"] = len(work.entities)

    def _fit_weights(self, examples: Sequence[Mapping[str, Any]], options: TuneOptions) -> Mapping[str, Any]:
        _ = options
        kws = list(self.model.weights["keywords"])
        for ex in examples:
            for kw in ex.get("keywords", ()):
                if kw not in kws:
                    kws.append(str(kw))
        return {**self.model.weights, "keywords": kws}

    def _on_model_updated(self) -> None:
        self.updated_count += 1


def _naive_averaged_perceptron_fit(
    head: LinearMultiClassHead,
    samples: Sequence[tuple[str, Mapping[str, float], str]],
    *,
    epochs: int = 8,
    lr: float = 0.25,
) -> LinearMultiClassHead:
    """Reference naive step-by-step averaged perceptron for exact mathematical equivalence tests."""
    ref = LinearMultiClassHead.from_dict(head.to_dict())
    encoded = [(set(tokenize_unigrams_bigrams(t)), {k: float(v) for k, v in f.items()}, lbl) for t, f, lbl in samples]
    avg_bias = {c: 0.0 for c in ref.classes}
    avg_tok: dict[str, dict[str, float]] = {c: {} for c in ref.classes}
    avg_feat: dict[str, dict[str, float]] = {c: {} for c in ref.classes}
    steps = 0
    for _ in range(epochs):
        for toks, feats, gold in encoded:
            steps += 1
            scores = ref._score_encoded(toks, feats)
            pred = max(ref.classes, key=lambda c: (scores[c], c == gold))
            if pred != gold or scores[gold] <= 0.0:
                ref.bias[gold] += lr
                for tok in toks:
                    ref.tokens[gold][tok] = ref.tokens[gold].get(tok, 0.0) + lr
                for k, v in feats.items():
                    ref.features[gold][k] = ref.features[gold].get(k, 0.0) + lr * v
                if pred != gold:
                    ref.bias[pred] -= lr
                    for tok in toks:
                        ref.tokens[pred][tok] = ref.tokens[pred].get(tok, 0.0) - lr
                    for k, v in feats.items():
                        ref.features[pred][k] = ref.features[pred].get(k, 0.0) - lr * v
            for c in ref.classes:
                avg_bias[c] += ref.bias[c]
                for tok, w in ref.tokens[c].items():
                    avg_tok[c][tok] = avg_tok[c].get(tok, 0.0) + w
                for k, w in ref.features[c].items():
                    avg_feat[c][k] = avg_feat[c].get(k, 0.0) + w
    inv = 1.0 / steps
    for c in ref.classes:
        ref.bias[c] = avg_bias[c] * inv
        ref.tokens[c] = {t: w * inv for t, w in avg_tok[c].items() if abs(w * inv) > 1e-6}
        ref.features[c] = {k: w * inv for k, w in avg_feat[c].items() if abs(w * inv) > 1e-6}
    return ref


class ExtensionSdkTests(unittest.TestCase):
    def test_minimal_custom_base_domain_module_full_lifecycle(self) -> None:
        orch = DomainOrchestrator()
        mod = _SampleCustomExtension()
        orch.register(mod)

        doc = DomainDocument(
            doc_id="custom_1",
            family_id="fam_c1",
            cohort="validation",
            source_sha="rev_good",
            blocks=(
                DomainBlock(
                    "b1", page=1, role="paragraph", text="Industrial widget A", address={"part": "p1", "ref": "r1"}
                ),
                DomainBlock("b2", page=1, role="paragraph", text="Unrelated note", address={"part": "p1", "ref": "r2"}),
                DomainBlock(
                    "b3",
                    page=1,
                    role="paragraph",
                    text="Hidden widget",
                    visibility="hidden",
                    address={"part": "p1", "ref": "r3"},
                ),
                DomainBlock("b4", page=1, role="unreadable", text="gap", address={"part": "p1", "ref": "r4"}),
            ),
        )
        res = orch.run(
            "sample_custom_domain", doc, ctx=ExecutionContext(gate_epoch=2, expected_epoch=2, validate_outputs=True)
        )
        self.assertFalse(res.invalidated)
        self.assertEqual(len(res.entities), 1)
        self.assertEqual(res.entities[0]["label"], "Industrial widget A")
        self.assertTrue(res.coverage_accounting["balanced"])
        self.assertEqual(res.coverage_accounting["accepted_count"], 1)
        self.assertEqual(res.coverage_accounting["ignored_count"], 2)
        self.assertEqual(res.coverage_accounting["gap_count"], 1)
        self.assertEqual(len(res.provenance_dag["dag_merkle_sha256"]), 64)

        # Revocation and stale gate_epoch fail closed with zero partial entities.
        rev_res = orch.run("sample_custom_domain", doc, ctx=ExecutionContext(revoked_revs=("rev_good",), gate_epoch=2))
        self.assertTrue(rev_res.invalidated)
        self.assertEqual(rev_res.entities, ())
        self.assertTrue(rev_res.coverage_accounting["balanced"])
        self.assertTrue(rev_res.provenance_dag["wasInvalidatedBy"])

        stale_res = orch.run("sample_custom_domain", doc, ctx=ExecutionContext(gate_epoch=2, expected_epoch=3))
        self.assertTrue(stale_res.invalidated)
        self.assertEqual(stale_res.entities, ())
        self.assertEqual(stale_res.gaps[0]["reason"], "gate_epoch_stale")

        # validate_outputs=True rejects schema-violating entities fail-closed.
        bad_orch = DomainOrchestrator()
        bad_orch.register(_SampleCustomExtension(emit_invalid=True))
        with self.assertRaises(jsonschema.ValidationError):
            bad_orch.run("sample_custom_domain", doc, validate_outputs=True)

        # Uniform TuneOptions forwarding + reserved_families guard + _on_model_updated hook.
        tuned = orch.tune(
            "sample_custom_domain",
            [{"family_id": "fam_tr", "cohort": "train", "keywords": ["gadget"]}],
            new_version="1.1.0",
            options=TuneOptions(reserved_families=("fam_reserved",)),
        )
        self.assertIn("gadget", tuned.weights["keywords"])
        self.assertEqual(mod.updated_count, 1)
        with self.assertRaisesRegex(ValueError, "domain_family_reserved"):
            orch.tune(
                "sample_custom_domain",
                [{"family_id": "fam_reserved", "cohort": "train", "keywords": ["x"]}],
                new_version="1.2.0",
                options=TuneOptions(reserved_families=("fam_reserved",)),
            )

    def test_orchestrator_uniform_execution_and_revocation_across_all_three_extensions(self) -> None:
        orch = DomainOrchestrator()
        orch.register(EstimateExtension())
        orch.register(TechnicalSpecExtension())
        orch.register(ProcurementReconcileExtension())

        est_doc = DomainDocument(
            doc_id="uni_est",
            family_id="fam_u1",
            cohort="validation",
            source_sha="rev_est_1",
            blocks=(
                DomainBlock(
                    "t1",
                    page=1,
                    role="table",
                    text="",
                    address={"part": "p1", "ref": "t1"},
                    table={
                        "rows": 2,
                        "cols": 4,
                        "cells": [
                            {"row": 0, "col": 0, "text": "Наименование"},
                            {"row": 0, "col": 1, "text": "Кол-во"},
                            {"row": 0, "col": 2, "text": "Цена"},
                            {"row": 0, "col": 3, "text": "Стоимость"},
                            {"row": 1, "col": 0, "text": "Монтаж"},
                            {"row": 1, "col": 1, "text": "2"},
                            {"row": 1, "col": 2, "text": "100,00"},
                            {"row": 1, "col": 3, "text": "200,00"},
                        ],
                    },
                ),
            ),
        )
        tz_doc = DomainDocument(
            doc_id="uni_tz",
            family_id="fam_u2",
            cohort="validation",
            source_sha="rev_tz_1",
            blocks=(
                DomainBlock(
                    "p1",
                    page=1,
                    role="paragraph",
                    text="Шкаф управления ВРУ-1 IP54",
                    address={"part": "p1", "ref": "p1"},
                    numbers=(NumericObservation("10", Decimal("10"), "кВт"),),
                ),
            ),
        )
        rec_doc = DomainDocument(
            doc_id="uni_rec",
            family_id="fam_u3",
            cohort="validation",
            blocks=(
                DomainBlock(
                    "lsr1",
                    page=1,
                    role="row",
                    text="Монтаж шкафа ВРУ-1",
                    address={"part": "p1", "ref": "lsr1"},
                    metadata={
                        "doc_type": "LSR",
                        "source_rev": "rev_rec_1",
                        "item_id": "L1",
                        "unit": "шт",
                        "quantity": "1",
                        "amount": "500.00",
                    },
                ),
                DomainBlock(
                    "tz1",
                    page=2,
                    role="row",
                    text="Шкаф ВРУ-1",
                    address={"part": "p2", "ref": "tz1"},
                    metadata={
                        "doc_type": "TZ",
                        "source_rev": "rev_rec_2",
                        "item_id": "T1",
                        "unit": "шт",
                        "quantity": "1",
                        "amount": "500.00",
                    },
                ),
            ),
        )

        # All 3 validate cleanly under validate_outputs=True and reject revoked revs / stale epochs fail-closed.
        for family, doc, rev in (
            ("estimates_domain", est_doc, "rev_est_1"),
            ("tz_domain", tz_doc, "rev_tz_1"),
            ("procurement_reconcile", rec_doc, "rev_rec_1"),
        ):
            ok = orch.run(family, doc, ctx=ExecutionContext(gate_epoch=3, expected_epoch=3, validate_outputs=True))
            self.assertFalse(ok.invalidated, family)
            self.assertTrue(ok.entities, family)
            self.assertTrue(ok.coverage_accounting["balanced"], family)

            revoked = orch.run(family, doc, ctx=ExecutionContext(revoked_revs=(rev,), gate_epoch=3))
            self.assertTrue(revoked.invalidated, family)
            self.assertEqual(revoked.entities, (), family)
            self.assertTrue(revoked.coverage_accounting["balanced"], family)

            stale = orch.run(family, doc, ctx=ExecutionContext(gate_epoch=2, expected_epoch=3))
            self.assertTrue(stale.invalidated, family)
            self.assertEqual(stale.entities, (), family)

        # TuneOptions(weights_dir=...) forwarded uniformly through DomainOrchestrator.tune().
        with Scratch() as folder:
            wdir = Path(folder) / "orch_weights"
            tuned = orch.tune(
                "estimates_domain",
                [
                    {
                        "family_id": "fam_orch_t",
                        "cohort": "train",
                        "column_examples": [{"text": "Шифровка", "col_type": "text", "label": "code"}],
                    }
                ],
                new_version="2.3.0",
                options=TuneOptions(weights_dir=wdir),
            )
            self.assertEqual(tuned.weights_dir, str(wdir))
            self.assertTrue((wdir / "weights_manifest.json").is_file())

    def test_seed_sql_verification_and_generation_for_all_extensions(self) -> None:
        for ext_dir, ext_obj in (
            ("estimates", EstimateExtension()),
            ("tz", TechnicalSpecExtension()),
            ("procurement_reconcile", ProcurementReconcileExtension()),
        ):
            sql_text = (ROOT / "extensions" / ext_dir / "seed.sql").read_text(encoding="utf-8")
            receipt = verify_seed_sql(ext_obj.descriptor, sql_text)
            self.assertTrue(receipt.verified, f"{ext_dir}: {receipt.errors}")
            self.assertEqual(len(receipt.spec_sha256 or ""), 64)

            generated = generate_seed_sql(ext_obj.descriptor, domain=ext_dir)
            gen_receipt = verify_seed_sql(ext_obj.descriptor, generated)
            self.assertTrue(gen_receipt.verified, f"{ext_dir} generated: {gen_receipt.errors}")

        # Tampered / drifted seed.sql rejected fail-closed.
        est_desc = EstimateExtension().descriptor
        bad_sql = generate_seed_sql(est_desc, domain="estimates").replace("estimates_d12_v2", "drifted_rules", 1)
        bad_receipt = verify_seed_sql(est_desc, bad_sql)
        self.assertFalse(bad_receipt.verified)
        self.assertIn("divergent_sha256_payloads", bad_receipt.errors)

    def test_merkle_root_rust_byte_for_byte_parity_and_collision_resistance(self) -> None:
        edges = [
            ProvEdge(f"src_{i}", f"tgt_{i}", "primary_value", {"part": "p1", "ref": f"r{i}"}, "rev_a") for i in range(5)
        ]
        # Exact golden vectors verified by Rust `crates/core/src/extensions/gate/mod.rs::merkle_golden_vectors_match_python_sdk`.
        rust_vectors = (
            "a6c79a096c55326c7c4b9d3abc1e1144efff57720829650df867a1040ca1414d",
            "e3edc95e9b3a126fe011ca80a8125ec5a4dd630fba2c110f1ce5bb590a6210ba",
            "1e3bca3785ddc458b0b4cf0526dfa0257a2f61b67e931170991ecb40a7ca234d",
            "81ee40fe5616b0161e47777538434f9b0dad3e0f7dd95cfd961a0de141bd8891",
            "0eacf333e516cd87b392e99ae55d1de5687fc3d8024e63d4cb80e9da40d120e8",
            "093d41115ba0be75e6c87b8d902201b253566364821f019e59aab9979b030e2c",
        )
        for n, want in enumerate(rust_vectors):
            self.assertEqual(compute_dag_merkle_sha256(edges[:n]), want, f"n={n}")
        dup3 = compute_dag_merkle_sha256([edges[0], edges[1], edges[2], edges[2]])
        self.assertEqual(dup3, "ec5c6e68f2b6c0535b1f4c01d53ece6527dda5914dc8fb3ad9bee0d123d3e97a")
        self.assertNotEqual(dup3, rust_vectors[3])

    def test_honest_backend_reporting_onnx_lightgbm_and_tz_gliner(self) -> None:
        # 1. OnnxTextEncoder: fallback reports honestly; compatible session+tokenizer actually runs ONNX.
        enc_default = OnnxTextEncoder()
        self.assertEqual(enc_default.backend, "char_ngram_fallback")
        self.assertEqual(enc_default.fallback_reason, "no_onnx_model_configured")

        class _MockSession:
            def __init__(self) -> None:
                self.calls = 0

            def get_inputs(self) -> list[Any]:
                return []

            def run(self, _out: Any, feeds: dict[str, Any]) -> list[list[list[float]]]:
                self.calls += 1
                assert "input_ids" in feeds
                return [[[1.0, 0.0, 0.0, 0.0]]]

        enc_live = OnnxTextEncoder(dim=4, tokenizer=lambda s: {"input_ids": [[len(s)]]})
        mock_sess = _MockSession()
        enc_live._session = mock_sess
        enc_live._onnx_ready = True
        enc_live._fallback_reason = None
        self.assertEqual(enc_live.backend, "onnxruntime_cpu")
        self.assertIsNone(enc_live.fallback_reason)
        vec = enc_live.encode("hello")
        self.assertEqual(mock_sess.calls, 1)
        self.assertEqual(vec, (1.0, 0.0, 0.0, 0.0))

        # 2. LightGbmColumnClassifier: never claims "lightgbm" unless booster is invoked.
        clf = LightGbmColumnClassifier({"qty": ["кол-во"], "total": ["стоимость"]}, enc_default)
        self.assertEqual(clf.backend, "heuristic_fallback")
        self.assertEqual(clf.fallback_reason, "no_lightgbm_model_configured")

        class _MockBooster:
            def __init__(self) -> None:
                self.calls = 0

            def num_feature(self) -> int:
                return 7

            def predict(self, x: list[list[float]]) -> list[list[float]]:
                self.calls += 1
                assert len(x[0]) == 7
                return [[0.15, 0.85]]

        booster = _MockBooster()
        clf._booster = booster
        clf._booster_ready = True
        clf._fallback_reason = None
        self.assertEqual(clf.backend, "lightgbm")
        role, score = clf.predict_role("Стоимость")
        self.assertEqual(booster.calls, 1)
        self.assertEqual((role, score), ("total", 0.85))

        # 3. TZ GLiNER backend telemetry is honest whether disabled or enabled.
        tz_doc = DomainDocument(
            doc_id="tz_honest",
            family_id="fam_h",
            cohort="validation",
            blocks=(
                DomainBlock(
                    "p1", page=1, role="paragraph", text="Шкаф управления IP65", address={"part": "p1", "ref": "r1"}
                ),
            ),
        )
        res_off = TechnicalSpecExtension().analyze(tz_doc)
        self.assertFalse(res_off.stats["gliner_invoked"])
        self.assertEqual(res_off.stats["gliner_backend"], "lexicon_dfa_only")

        res_on = TechnicalSpecExtension(use_gliner=True).analyze(tz_doc)
        self.assertTrue(res_on.stats["gliner_invoked"])
        self.assertEqual(res_on.stats["gliner_backend"], "offline_aho_unicode_dfa")

    def test_lazy_averaged_perceptron_exact_equivalence_and_perf_helpers(self) -> None:
        samples = [
            ("Шифр расценки ФЕР", {"col_type:text": 1.0}, "code"),
            ("Наименование работ и затрат", {"col_type:text": 1.0}, "name"),
            ("Стоимость всего руб", {"col_type:numeric": 1.0}, "total"),
            ("Итого сумма к оплате", {"col_type:numeric": 1.0}, "total"),
            ("Код позиции сметы", {"col_type:text": 1.0}, "code"),
            ("Описание оборудования", {"col_type:text": 1.0}, "name"),
        ]
        init = LinearMultiClassHead(
            classes=("code", "name", "total"),
            bias={"code": 0.1, "name": -0.05, "total": 0.0},
            tokens={"code": {"код": 0.2}},
        )
        ref = _naive_averaged_perceptron_fit(init, samples, epochs=6, lr=0.25)
        lazy = LinearMultiClassHead.from_dict(init.to_dict())
        lazy.fit(samples, epochs=6, lr=0.25)
        self.assertEqual(lazy.to_dict(), ref.to_dict())

        # Pre-quantized discover_arithmetic_triples and two-pointer _numeric_overlap.
        rows = [
            (r, {0: str(r + 1), 1: "10,50", 2: str(Decimal(r + 1) * Decimal("10.50")), 3: "999"}) for r in range(40)
        ]
        triples = discover_arithmetic_triples(rows)
        self.assertTrue(triples and triples[0][:3] == (0, 1, 2) and triples[0][3] == 1.0)
        self.assertAlmostEqual(
            _numeric_overlap([Decimal("10.00"), Decimal("50.00")], [Decimal("50.01"), Decimal("99.00")]), 0.5
        )

        # verify_tax_totals safely handles None VAT rate without raising InvalidOperation/TypeError.
        diags: list[Any] = []
        conflicts: list[dict[str, Any]] = []
        verify_tax_totals(
            {"total_amount": "120.00"},
            est_id="est_null_vat",
            totals=[{"kind": "vat", "label": "В т.ч. НДС", "amount": "20.00"}],
            passport={},
            item_count=1,
            item_sum=Decimal("100.00"),
            has_priced_item=True,
            unit_scale_rub=1,
            section_tol_pct=Decimal("0"),
            allowed_vat_rates=("22", "20", "10", "7", "5", "0"),
            has_usn_marker=False,
            has_vat_exempt_marker=False,
            diagnostics=diags,
            conflicts=conflicts,
        )

        # XSD registry cache returns intact verified data across repeated calls and rejects tampering.
        reg1 = verify_xsd_registry()
        reg2 = verify_xsd_registry()
        self.assertEqual(reg1, reg2)
        with Scratch() as folder:
            xsd_tmp = Path(folder) / "xsd_copy"
            xsd_tmp.mkdir()
            reg_file = xsd_tmp / "registry.json"
            reg_bytes = json.dumps({"profiles": [{"id": "p_test"}]}).encode("utf-8")
            reg_file.write_bytes(reg_bytes)
            import hashlib

            sha = hashlib.sha256(reg_bytes).hexdigest()
            (xsd_tmp / "SHA256SUMS").write_text(f"{sha}  registry.json\n", encoding="utf-8")
            self.assertEqual(verify_xsd_registry(xsd_tmp)["profiles"][0]["id"], "p_test")
            reg_file.write_bytes(b'{"profiles":[{"id":"tampered"}]}\n')
            with self.assertRaisesRegex(ValueError, "xsd_manifest_sha_mismatch"):
                verify_xsd_registry(xsd_tmp)


if __name__ == "__main__":
    unittest.main()
