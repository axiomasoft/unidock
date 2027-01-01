"""Verification parity tests for T18 item 9 (NR/SP 812/774, breakdown, gaps, USN, coverage, NMCK, 2026 audit)."""

from __future__ import annotations

import unittest
from decimal import Decimal

from extensions.estimates import (
    build_position_manifest,
    calculate_usn_input_vat_compensation,
    default_verification_registry,
    verify_estimate,
    verify_position_sequence,
)


class EstimatesVerificationParityTests(unittest.TestCase):
    def test_nr_sp_812_774_dual_rounding_modes_a_and_b(self) -> None:
        est_ok = {
            "estimate_id": "nrsp_ok",
            "items": [
                {
                    "row_index": 0,
                    "row_type": "item",
                    "quantity": "1",
                    "unit_price_curr": "1000.00",
                    "total_price_curr": "1000.00",
                    "attributes": {
                        "nr_sp": {
                            "fot_curr": "100.00",
                            "nr_rate_base": "95",
                            "nr_coeff": "0.9",
                            # Mode A: round(95*0.9)=86 -> 86.00; Mode B: 85.50
                            "nr_amount": "86.00",
                            "sp_rate_base": "60",
                            "sp_coeff": "0.85",
                            "sp_amount": "51.00",
                        }
                    },
                }
            ],
        }
        v_ok = verify_estimate(est_ok)
        self.assertNotIn("nr_calculation_mismatch", {n["code"] for n in v_ok["validation_notes"]})
        self.assertNotIn("sp_calculation_mismatch", {n["code"] for n in v_ok["validation_notes"]})

        est_mode_b = {
            **est_ok,
            "items": [
                {
                    **est_ok["items"][0],
                    "attributes": {
                        "nr_sp": {
                            "fot_curr": "100.00",
                            "nr_rate_base": "95",
                            "nr_coeff": "0.9",
                            "nr_amount": "85.50",
                        }
                    },
                }
            ],
        }
        self.assertNotIn(
            "nr_calculation_mismatch", {n["code"] for n in verify_estimate(est_mode_b)["validation_notes"]}
        )

        est_bad = {
            **est_ok,
            "items": [
                {
                    **est_ok["items"][0],
                    "attributes": {
                        "nr_sp": {
                            "fot_curr": "100.00",
                            "nr_rate_base": "95",
                            "nr_coeff": "0.9",
                            "nr_amount": "120.00",
                        }
                    },
                }
            ],
        }
        self.assertIn("nr_calculation_mismatch", {n["code"] for n in verify_estimate(est_bad)["validation_notes"]})

    def test_item_cost_breakdown_and_zpm_exceeds_em(self) -> None:
        est = {
            "estimate_id": "cb_err",
            "items": [
                {
                    "row_index": 0,
                    "row_type": "item",
                    "quantity": "1",
                    "unit_price_curr": "100.00",
                    "total_price_curr": "100.00",
                    "attributes": {
                        "cost_breakdown": {
                            "ozp_curr": "20.00",
                            "em_curr": "10.00",
                            "zpm_curr": "15.00",
                            "mat_curr": "30.00",
                            "direct_costs_curr": "70.00",
                        },
                        "nr_sp": {"nr_amount": "10.00", "sp_amount": "5.00"},
                    },
                }
            ],
        }
        codes = {n["code"] for n in verify_estimate(est)["validation_notes"]}
        self.assertIn("zpm_exceeds_em", codes)
        self.assertIn("item_direct_costs_mismatch", codes)
        self.assertIn("item_cost_breakdown_mismatch", codes)

    def test_unverified_sequence_does_not_expand_prices_into_repair_requests(self) -> None:
        items = [
            {"row_index": 0, "source_position_number": "1"},
            {"row_index": 1, "source_position_number": "24000.50"},
        ]
        estimate = {"items": items, "rows_expected": len(items)}
        manifest = build_position_manifest(estimate)
        self.assertEqual(manifest.mode, "unknown")
        self.assertIn("position_sequence_unverified", manifest.gaps)
        self.assertFalse(manifest.missing_positions)
        self.assertFalse(manifest.plan_backfill_windows())
        diags, missing = verify_position_sequence(items)
        self.assertFalse(missing)
        self.assertEqual([d.code for d in diags], ["position_sequence_unverified"])
        self.assertTrue(diags[0].non_reaskable)
        result = verify_estimate(estimate)
        self.assertNotEqual(result["validation_status"], "valid")
        self.assertFalse(any(t.get("missing_position_numbers") for t in result["repair_targets"]))

    def test_position_number_gaps_and_duplicates(self) -> None:
        items = [
            {"row_index": 0, "row_type": "item", "source_position_number": "1"},
            {"row_index": 1, "row_type": "item", "source_position_number": "3"},
            {"row_index": 2, "row_type": "item", "source_position_number": "3"},
            {"row_index": 3, "row_type": "item", "source_position_number": "5"},
        ]
        diags, missing = verify_position_sequence(items)
        self.assertEqual(missing, ["2", "4"])
        codes = {d.code for d in diags}
        self.assertIn("position_number_gap", codes)
        self.assertIn("position_number_duplicate", codes)

        res = verify_estimate({"estimate_id": "gap_est", "items": items})
        self.assertTrue(any(t.get("missing_position_numbers") for t in res["repair_targets"]))

    def test_usn_input_vat_compensation_calculator_and_verifier(self) -> None:
        calc = calculate_usn_input_vat_compensation(
            materials="1000.00",
            machines="200.00",
            machinist_salary="50.00",
            overhead="100.00",
            profit="100.00",
            equipment="0.00",
        )
        # Base = 1000 + (200-50) + 17.12 + 15.00 + 0 = 1182.12; * 0.22 = 260.0664 -> 260.07
        self.assertEqual(calc.taxable_base, Decimal("1182.12"))
        self.assertEqual(calc.computed_compensation, Decimal("260.07"))

        est_bad = {
            "estimate_id": "usn_comp",
            "items": [{"row_index": 0, "row_type": "item", "total_price_curr": "1400.00"}],
            "totals": [
                {"kind": "materials", "amount": "1000.00"},
                {"kind": "machines", "amount": "200.00"},
                {"kind": "machinist_salary", "amount": "50.00"},
                {"kind": "overhead", "amount": "100.00"},
                {"kind": "profit", "amount": "100.00"},
                {"kind": "subtotal_no_vat", "amount": "1400.00"},
                {"kind": "input_vat_compensation", "amount": "99.00"},
                {"kind": "grand_total", "amount": "1499.00"},
            ],
        }
        v_bad = verify_estimate(est_bad, has_usn_marker=True)
        self.assertIn("usn_input_vat_compensation_mismatch", {n["code"] for n in v_bad["validation_notes"]})

        est_ok = {
            **est_bad,
            "totals": [
                *(t for t in est_bad["totals"] if t["kind"] not in ("input_vat_compensation", "grand_total")),
                {"kind": "input_vat_compensation", "amount": "260.07"},
                {"kind": "grand_total", "amount": "1660.07"},
            ],
        }
        v_ok = verify_estimate(est_ok, has_usn_marker=True)
        self.assertNotIn("usn_input_vat_compensation_mismatch", {n["code"] for n in v_ok["validation_notes"]})

    def test_cost_coverage_nmck_and_2026_audit_orders(self) -> None:
        self.assertIn("regulatory_2026", default_verification_registry().list_rule_ids())
        est = {
            "estimate_id": "audit_2026",
            "calc_method": "resource_index",
            "regulatory_base": "ФЕР-2001",
            "passport": {
                "frsn_date": "2026-11-01",
                "nmck_limit": "900.00",
                "nmck_base_amount": "800.00",
                "nmck_deflator_index": "1.05",
            },
            "items": [
                {
                    "row_index": 0,
                    "row_type": "item",
                    "quantity": "1",
                    "unit_price_curr": "500.00",
                    "total_price_curr": "500.00",
                    "index_value": "5.2",
                    "attributes": {"nr_sp": {"nr_table_item": 110, "nr_coeff": "1.03", "sp_rate_base": "150"}},
                },
                {
                    "row_index": 1,
                    "row_type": "item",
                    "name": "No price",
                },
            ],
            "totals": [
                {"kind": "subtotal_no_vat", "amount": "1000.00"},
                {"kind": "vat", "amount": "200.00", "rate": "20", "label": "НДС 20%"},
                {"kind": "grand_total", "amount": "1200.00"},
            ],
        }
        codes = {n["code"] for n in verify_estimate(est)["validation_notes"]}
        self.assertIn("missing_prices", codes)
        self.assertIn("cost_coverage_incomplete", codes)
        self.assertIn("nmck_exceeded", codes)
        self.assertIn("nmck_deflator_mismatch", codes)
        self.assertIn("audit_209_pr_banned_coeff", codes)
        self.assertIn("audit_210_pr_sp_range", codes)
        self.assertIn("vat_rate_inertia_20_vs_22", codes)
        self.assertIn("audit_42_pr_outdated_base", codes)
        self.assertIn("audit_42_pr_missing_index_letter", codes)

        est_under = {
            **est,
            "passport": {"frsn_date": "2026-11-01", "nmck_limit": "2000.00"},
            "items": [est["items"][0]],
        }
        codes_under = {n["code"] for n in verify_estimate(est_under)["validation_notes"]}
        self.assertIn("nmck_variance_recorded", codes_under)


if __name__ == "__main__":
    unittest.main()
