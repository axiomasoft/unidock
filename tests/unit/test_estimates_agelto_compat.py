"""Tests for Agelto-compatible estimate contracts, Level-4 verifiers, prompts, and training bridge."""

from __future__ import annotations

import json
import unittest
from decimal import Decimal
from pathlib import Path

import jsonschema

from adapters.extensions import DomainBlock, DomainDocument
from extensions.estimates import (
    EstimateExtension,
    attached_v2_to_training_example,
    attached_v2_to_unidock,
    compact_v3_from_attached_v2,
    decide_reask,
    evaluate_quantity_formula,
    hydrate_compact_v3,
    load_prompt_bundle,
    train_and_evaluate,
    triage_discrepancies,
    unidock_to_attached_v2,
    verify_estimate,
    verify_ks2_against_lsr,
    verify_ks3,
    verify_vor,
)
from extensions.estimates.engine.classify import (
    is_service_sheet,
    is_smeta_ru_structured_sheet,
    score_document_priority,
)
from ops.scratch import Scratch

ROOT = Path(__file__).resolve().parents[2]


def _est_schema() -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(
        json.loads((ROOT / "extensions/estimates/schema.json").read_text(encoding="utf-8"))
    )


def _model_weights() -> dict:
    return json.loads((ROOT / "extensions/estimates/model.json").read_text(encoding="utf-8"))["weights"]


class EstimatesAgeltoCompatTests(unittest.TestCase):
    def test_quantity_formula_evaluator_exact_decimal(self) -> None:
        ok = evaluate_quantity_formula("(1 000,5 + 2,5) * 2 / 4")
        self.assertTrue(ok.valid)
        self.assertEqual(ok.value, Decimal("501.5000000"))

        self.assertEqual(evaluate_quantity_formula("10 / 0").error_code, "division_by_zero")
        self.assertEqual(evaluate_quantity_formula("2 + __import__('os')").error_code, "invalid_character")
        self.assertEqual(evaluate_quantity_formula("   ").error_code, "empty_formula")
        self.assertEqual(evaluate_quantity_formula("(1 + 2").error_code, "unmatched_parenthesis")
        self.assertEqual(evaluate_quantity_formula("1" * 600).error_code, "expression_too_long")

    def test_vor_verification_prices_formulas_and_lsr_matching(self) -> None:
        vor = {
            "estimate_id": "vor_1",
            "ordinal": 1,
            "passport": {"type": "vor"},
            "items": [
                {
                    "row_index": 0,
                    "row_type": "item",
                    "name": "Устройство бетонной подготовки",
                    "unit": "100 м3",
                    "quantity": "1.5",
                    "attributes": {"vor_formula": "1 + 0,5"},
                },
                {
                    "row_index": 1,
                    "row_type": "item",
                    "name": "Кладка стен",
                    "unit": "м3",
                    "quantity": "10",
                    "unit_price_curr": "500.00",
                    "attributes": {"vor_formula": "2 * 4"},
                },
            ],
            "totals": [],
        }
        lsr = {
            "items": [
                {"row_type": "item", "name": "Устройство бетонной подготовки", "unit": "м3", "quantity": "140"},
            ]
        }
        diags = verify_vor(vor, paired_lsr=lsr)
        codes = {d.code for d in diags}
        self.assertIn("vor_unexpected_price", codes)
        self.assertIn("vor_formula_mismatch", codes)
        self.assertIn("vor_lsr_volume_mismatch", codes)

        res = verify_estimate(vor, paired_lsr=lsr)
        self.assertEqual(res["validation_status"], "suspicious")
        self.assertEqual(res["repair_targets"], [])

    def test_ks2_and_ks3_cross_document_verifiers(self) -> None:
        lsr = {
            "items": [
                {
                    "row_type": "item",
                    "source_position_number": "1",
                    "code": "ГЭСН 01-01",
                    "unit": "м3",
                    "quantity": "100",
                },
            ]
        }
        prior_ks2 = {
            "items": [
                {
                    "row_type": "item",
                    "source_position_number": "1",
                    "code": "ГЭСН 01-01",
                    "unit": "м3",
                    "quantity": "70",
                    "total_price_curr": "700.00",
                },
            ]
        }
        curr_ks2 = {
            "estimate_id": "ks2_2",
            "ordinal": 1,
            "passport": {"type": "act"},
            "items": [
                {
                    "row_index": 0,
                    "row_type": "item",
                    "source_position_number": "1",
                    "code": "ГЭСН 01-01",
                    "unit": "м3",
                    "quantity": "40",
                    "total_price_curr": "400.00",
                },
            ],
        }
        ks2_codes = {d.code for d in verify_ks2_against_lsr(curr_ks2, lsr, prior_ks2_acts=(prior_ks2,))}
        self.assertIn("ks2_cumulative_exceeds_lsr", ks2_codes)

        prev_ks3 = {
            "passport": {"period_end": "2026-05-31"},
            "rows": [
                {
                    "row_index": 0,
                    "row_type": "summary_row",
                    "code": "ИТОГ",
                    "name": "Всего",
                    "attributes": {
                        "ks3_amounts": {
                            "since_start": "1000.00",
                            "since_year_start": "500.00",
                            "reporting_period": "200.00",
                        }
                    },
                }
            ],
        }
        bad_ks3 = {
            "passport": {"type": "ks3", "period_end": "2026-06-30"},
            "rows": [
                {
                    "row_index": 0,
                    "row_type": "summary_row",
                    "code": "ИТОГ",
                    "name": "Всего",
                    "attributes": {
                        "ks3_amounts": {
                            "since_start": "1100.00",
                            "since_year_start": "900.00",
                            "reporting_period": "150.00",
                        }
                    },
                }
            ],
            "totals": [{"kind": "subtotal_no_vat", "amount": "150.00"}],
        }
        ks3_codes = {d.code for d in verify_ks3(bad_ks3, previous_ks3=prev_ks3, paired_ks2_acts=(curr_ks2,))}
        self.assertIn("ks3_period_balance_violation", ks3_codes)
        self.assertIn("ks3_ks2_reconciliation_mismatch", ks3_codes)

    def test_triage_and_reask_budget_gate(self) -> None:
        ver_res = {
            "validation_status": "arithmetic_discrepancy_flagged",
            "validation_notes": [{"code": "section_subtotal_mismatch", "severity": "error", "non_reaskable": False}],
            "repair_targets": [{"declared_subtotal": "100.00", "computed_subtotal": "95.00", "delta": "5.00"}],
        }
        self.assertEqual(triage_discrepancies(ver_res, analysis_track="track1_native"), "probable_author_error")
        self.assertEqual(
            decide_reask(
                ver_res, analysis_track="track1_native", primary_cost_usd="1.00", reask_estimated_cost_usd="0.10"
            )["reason"],
            "deterministic_track_source_error",
        )
        self.assertEqual(
            decide_reask(ver_res, reask_count=1, primary_cost_usd="1.00", reask_estimated_cost_usd="0.10")["reason"],
            "reask_exhausted",
        )
        self.assertEqual(
            decide_reask(ver_res, primary_cost_usd="1.00", reask_estimated_cost_usd="0.50")["reason"],
            "budget_cap_exceeded",
        )
        approved = decide_reask(ver_res, primary_cost_usd="1.00", reask_estimated_cost_usd="0.20")
        self.assertTrue(approved["should_reask"])
        self.assertEqual(approved["prompt_step"], "extraction:repair")

    def test_wire_v3_v2_unidock_roundtrip_and_composite_index(self) -> None:
        compact = {
            "e": [
                {
                    "o": 1,
                    "cur": "RUB",
                    "en": "02-01-01",
                    "sh": "ЛСР",
                    "ta": "244.00",
                    "pp": {"et": "local_estimate", "cm": "base_index", "tr": "osno_vat_22", "vr": "22"},
                    "r": [
                        {
                            "i": 1,
                            "t": "P",
                            "p": "1",
                            "c": "ФЕР 01-01",
                            "n": "Монтаж",
                            "u": "шт",
                            "q": "2",
                            "ub": "50.00",
                            "cu": "100.00",
                            "ct": "200.00",
                            "iv": "32.15; 14.87; 7.94",
                            "rs": [["MT", "ФССЦ-1", "Болт", "шт", "10", "5.00"]],
                        }
                    ],
                    "tt": [
                        {"id": "t1", "l": "Итого без НДС", "k": "snv", "v": "200.00"},
                        {"id": "t2", "pid": "t1", "l": "НДС 22%", "k": "vat", "rt": "22", "v": "44.00"},
                        {"id": "t3", "l": "Всего с НДС", "k": "gt", "v": "244.00"},
                    ],
                }
            ]
        }
        v2 = hydrate_compact_v3(compact)
        row0 = v2["estimates"][0]["rows"][0]
        self.assertIsNone(row0["index_value"])
        self.assertEqual(row0["index_code"], "32.15; 14.87; 7.94")

        uni = attached_v2_to_unidock(v2["estimates"][0])
        _est_schema().validate(uni)
        back_v2 = unidock_to_attached_v2(uni)
        self.assertEqual(back_v2["estimate_number"], "02-01-01")
        self.assertEqual(back_v2["rows"][0]["resources"][0]["resource_type"], "material")

        repacked = compact_v3_from_attached_v2({"estimates": [back_v2]})
        self.assertEqual(repacked["e"][0]["r"][0]["t"], "P")
        self.assertEqual(repacked["e"][0]["tt"][2]["k"], "gt")

    def test_prompts_service_sheets_and_priority(self) -> None:
        bundle = load_prompt_bundle("extraction:attached_full")
        self.assertEqual(len(bundle["rules_hash"]), 64)
        self.assertIn("421/пр", bundle["system"])
        self.assertIn("source_location", bundle["user"])
        self.assertIn("column_role_tokens", bundle["dictionaries"])

        w = _model_weights()
        self.assertTrue(is_service_sheet(w, "RV_DATA", "hidden"))
        self.assertFalse(is_service_sheet(w, "SmtRes", "veryHidden"))
        self.assertTrue(is_smeta_ru_structured_sheet(w, "SmtRes"))
        self.assertFalse(is_service_sheet(w, "ЛСР № 1", "visible"))
        self.assertGreater(score_document_priority(w, "Локальный сметный расчет БИМ"), 0)
        self.assertLess(score_document_priority(w, "Проект контракта извещение протокол"), 0)

        doc = DomainDocument(
            doc_id="svc_skip",
            family_id="fam_svc",
            cohort="validation",
            blocks=(
                DomainBlock(
                    "hidden1", page=1, role="table", text="", visibility="hidden", metadata={"sheet_name": "RV_DATA"}
                ),
            ),
        )
        res = EstimateExtension().analyze(doc)
        self.assertEqual(res.stats["estimates_found"], 0)
        self.assertEqual(res.coverage_accounting["ignored_count"], 1)

    def test_attached_training_bridge_and_d15_isolation(self) -> None:
        sample = {
            "estimates": [
                {
                    "ordinal": 1,
                    "rows": [
                        {"row_type": "section_header", "name": "Раздел 1. Земляные работы"},
                        {
                            "row_type": "item",
                            "name": "Разработка грунта",
                            "code": "01-01",
                            "quantity": "10",
                            "unit_price_curr": "50",
                            "total_price_curr": "500",
                        },
                    ],
                    "totals": [{"label": "Всего по смете с НДС", "kind": "grand_total", "rate": None}],
                }
            ]
        }
        train_ex = [attached_v2_to_training_example(sample, family_id="fam_tr_1", cohort="train", doc_id="d1")]
        val_ex = [attached_v2_to_training_example(sample, family_id="fam_val_1", cohort="validation", doc_id="d2")]
        hold_ex = [attached_v2_to_training_example(sample, family_id="fam_hold", cohort="holdout", doc_id="d3")]

        with self.assertRaisesRegex(ValueError, "domain_cohort_leak"):
            train_and_evaluate(hold_ex, val_ex)
        with self.assertRaisesRegex(ValueError, "domain_family_overlap"):
            train_and_evaluate(train_ex, train_ex)

        with Scratch() as tmp:
            out = train_and_evaluate(train_ex, val_ex, weights_dir=Path(tmp) / "weights")
            self.assertEqual(out["metrics"]["row_type_classifier"]["count"], 2)
            self.assertEqual(out["metrics"]["total_kind_classifier"]["count"], 1)
            self.assertTrue((Path(tmp) / "weights" / "weights_manifest.json").is_file())


if __name__ == "__main__":
    unittest.main()
