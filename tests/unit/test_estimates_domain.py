"""Unit tests for the universal estimates D12 schema, unit math, and 4-level verifier."""

from __future__ import annotations

import json
import unittest
from decimal import Decimal
from pathlib import Path

import jsonschema

from extensions.estimates import canonical_unit_base, normalize_unit, verify_estimate
from extensions.estimates.verification import (
    check_dual_rounding_equation,
    inspect_bim_rim_column_swap,
    resolve_authoritative_grand_total,
)

ROOT = Path(__file__).resolve().parents[2]


def _schema_dict() -> dict:
    return json.loads((ROOT / "extensions/estimates/schema.json").read_text(encoding="utf-8"))


def _schema_validator() -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(_schema_dict())


class EstimatesDomainTests(unittest.TestCase):
    def test_universal_schema_has_no_form_variant_crutches_and_accepts_dynamic_data(self) -> None:
        raw_text = (ROOT / "extensions/estimates/schema.json").read_text(encoding="utf-8")
        for forbidden in (
            "form_variant",
            "bim_421_12col",
            "rim_421_12col",
            "mds_81_35_11col",
            "resource_421_10col",
            "ks2_okud_0322005",
            "ks3_okud_0322001",
            "vor_3_01",
            "market_analysis_4_02",
            "object_estimate_3_01",
            "summary_estimate_3_01",
            "osno_vat_22",
        ):
            self.assertNotIn(forbidden, raw_text, f"hardcoded form/regime token in schema.json: {forbidden}")

        validator = _schema_validator()
        validator.check_schema(_schema_dict())

        # Accepts arbitrary dynamic regimes, column roles, total kinds, passport & attributes.
        dynamic_estimate = {
            "estimate_id": "dyn_1",
            "ordinal": 1,
            "tax_regime": "future_regime_2028",
            "calc_method": "custom_hybrid_method",
            "validation_status": "valid_custom",
            "passport": {"custom_region": "СПб", "contract_ref": "Д-77"},
            "columns": [
                {"col_key": "custom_weight", "col_index": 12, "header_text": "Масса брутто, т", "role": "gross_weight"}
            ],
            "sections": [
                {"section_id": "s1", "parent_id": None, "position": 1, "title": "Этап A", "attributes": {"zone": "B"}}
            ],
            "items": [
                {
                    "row_index": 0,
                    "row_type": "custom_item",
                    "name": "Монтаж",
                    "quantity": "1",
                    "unit_price_curr": "100.00",
                    "total_price_curr": "100.00",
                    "extra_columns": {"custom_weight": "1.25"},
                    "attributes": {"arbitrary_flag": True},
                    "quality": {"custom_note": "verified"},
                }
            ],
            "totals": [
                {
                    "node_id": "t1",
                    "parent_id": None,
                    "position": 1,
                    "label": "Спецначисление за высокогорье",
                    "kind": "regional_alpine_surcharge",
                    "amount": "15.00",
                    "attributes": {"basis": "section:s1"},
                }
            ],
            "attributes": {"host_source": "external_erp"},
        }
        validator.validate(dynamic_estimate)

    def test_unit_normalization_and_canonical_base(self) -> None:
        self.assertEqual(normalize_unit("1 000 шт"), ("шт", Decimal("1000"), "шт"))
        self.assertEqual(normalize_unit("1\u00a0000\u202fшт"), ("шт", Decimal("1000"), "шт"))
        self.assertEqual(normalize_unit("100 м²"), ("м²", Decimal("100"), "м2"))
        self.assertEqual(normalize_unit("0,5 т"), ("т", Decimal("0.5"), "т"))
        self.assertEqual(normalize_unit("п.м."), ("п.м.", Decimal("1"), "м"))
        self.assertEqual(normalize_unit(""), ("", Decimal("1"), ""))
        self.assertEqual(normalize_unit(None), (None, Decimal("1"), ""))
        self.assertEqual(normalize_unit("0 шт"), ("0 шт", Decimal("1"), "0шт"))
        self.assertEqual(normalize_unit("100"), ("100", Decimal("1"), "100"))
        self.assertEqual(canonical_unit_base("кв. м."), "м2")
        self.assertEqual(canonical_unit_base("куб.м."), "м3")
        self.assertEqual(canonical_unit_base("штук"), "шт")

    def test_dual_rounding_equipment_bim_and_unit_multiplier(self) -> None:
        res_b = check_dual_rounding_equation(
            Decimal("3"),
            Decimal("10.004"),
            Decimal("34.50"),
            factors=(Decimal("1.15"),),
        )
        self.assertTrue(res_b["matched"])
        self.assertFalse(res_b["unit_multiplier_mismatch"])

        res_eq = check_dual_rounding_equation(
            Decimal("2"),
            Decimal("100"),
            Decimal("225.00"),
            extra_addon=Decimal("25.00"),
        )
        self.assertTrue(res_eq["matched"])

        res_bim = check_dual_rounding_equation(
            Decimal("2"),
            Decimal("50"),
            Decimal("650.00"),
            indexed_expected=Decimal("650.00"),
        )
        self.assertTrue(res_bim["matched"])

        res_mult = check_dual_rounding_equation(
            Decimal("200"),
            Decimal("50"),
            Decimal("100.00"),
            unit="100 шт",
        )
        self.assertFalse(res_mult["matched"])
        self.assertTrue(res_mult["unit_multiplier_mismatch"])

    def test_bim_rim_column_swap_detection_and_correction(self) -> None:
        rows = [
            (1, {0: "2", 1: "10", 2: "6", 3: "60", 4: "1.1", 5: "132"}),
            (2, {0: "5", 1: "20", 2: "4", 3: "80", 4: "1.0", 5: "400"}),
        ]
        bad_map = {0: "qty", 1: "price_base", 2: "cost_coeff", 3: "total_base", 4: "index_value", 5: "total"}
        header_texts = {2: "Индексы", 3: "В текущем уровне цен", 4: "Коэффициенты"}
        disambig = {
            "bim_col9_tokens": ["коэффициент"],
            "rim_col9_tokens": ["индекс"],
            "rim_col10_tokens": ["текущем"],
        }
        fixed, mode, diags = inspect_bim_rim_column_swap(rows, bad_map, header_texts, disambig)
        self.assertEqual(mode, "resource_index")
        self.assertEqual(fixed[2], "index_value")
        self.assertEqual(fixed[3], "price")
        self.assertEqual(fixed[4], "cost_coeff")
        self.assertTrue(any(d.code == "column10_swap_corrected" and d.non_reaskable for d in diags))

        bim_rows = [
            (1, {0: "2", 1: "10", 2: "1.5", 3: "30", 4: "5", 5: "150"}),
            (2, {0: "4", 1: "25", 2: "1.0", 3: "100", 4: "3", 5: "300"}),
        ]
        bad_bim_map = {0: "qty", 1: "price_base", 2: "index_value", 3: "price", 4: "cost_coeff", 5: "total"}
        bim_fixed, bim_mode, bim_diags = inspect_bim_rim_column_swap(
            bim_rows,
            bad_bim_map,
            {2: "Коэффициенты", 3: "Всего в баз. ценах", 4: "Индексы"},
            disambig,
        )
        self.assertEqual(bim_mode, "base_index")
        self.assertEqual(bim_fixed[2], "cost_coeff")
        self.assertEqual(bim_fixed[3], "total_base")
        self.assertEqual(bim_fixed[4], "index_value")
        self.assertTrue(any(d.code == "column10_swap_corrected" for d in bim_diags))

    def test_4_level_verifier_tax_regimes_scale_returnables_and_orders(self) -> None:
        totals_only_vat = [
            {"kind": "direct_costs", "amount": "500.00"},
            {"kind": "vat", "amount": "110.00"},
            {"kind": "returnable_informational", "amount": "50.00"},
        ]
        self.assertEqual(resolve_authoritative_grand_total(totals_only_vat), (None, None))
        totals_full = [
            {"kind": "subtotal_no_vat", "amount": "1000.00"},
            {"kind": "vat", "amount": "220.00"},
            {"kind": "grand_total", "amount": "1220.00"},
            {"kind": "returnable_informational", "amount": "100.00"},
        ]
        self.assertEqual(resolve_authoritative_grand_total(totals_full), ("1220.00", "grand_total"))

        est_osno = {
            "estimate_id": "e_osno",
            "passport": {"frsn_date": "2026-11-01", "unit_scale_rub": 1},
            "sections": [{"section_id": "sec_1", "title": "Раздел 1", "declared_subtotal": "1000.00"}],
            "items": [
                {
                    "page": 1,
                    "row": 1,
                    "row_index": 0,
                    "row_type": "item",
                    "section_id": "sec_1",
                    "quantity": "10",
                    "unit_price_curr": "100.00",
                    "total_price_curr": "1000.00",
                    "attributes": {"nr_sp": {"nr_table_item": 109, "nr_coeff": "1.15", "sp_rate_base": "20"}},
                }
            ],
            "totals": [
                {"kind": "subtotal_no_vat", "amount": "1000.00", "label": "Итого без НДС"},
                {"kind": "vat", "amount": "220.00", "rate": "22", "label": "НДС 22%"},
                {"kind": "grand_total", "amount": "1220.00", "label": "Всего по смете с НДС"},
                {"kind": "returnable_informational", "amount": "100.00", "label": "Возвратные суммы"},
            ],
        }
        v_osno = verify_estimate(est_osno)
        self.assertEqual(v_osno["tax_regime"], "osno_vat_22")
        self.assertEqual(v_osno["tax_rate"], "22")
        self.assertEqual(v_osno["total_amount"], "1220.00")
        codes = {n["code"] for n in v_osno["validation_notes"]}
        self.assertIn("audit_209_pr_banned_coeff", codes)
        self.assertIn("audit_210_pr_sp_range", codes)
        self.assertEqual(v_osno["validation_status"], "suspicious")

        est_ret_err = {
            **est_osno,
            "items": [{**est_osno["items"][0], "attributes": {}}],
            "totals": [
                {"kind": "subtotal_no_vat", "amount": "1000.00", "label": "Итого без НДС"},
                {"kind": "vat", "amount": "198.00", "rate": "22", "label": "НДС 22%"},
                {"kind": "grand_total", "amount": "1198.00", "label": "Всего по смете"},
                {"kind": "returnable_informational", "amount": "100.00", "label": "Возвратные суммы"},
            ],
        }
        v_ret = verify_estimate(est_ret_err)
        self.assertIn("returnable_subtracted_from_vat_base", {n["code"] for n in v_ret["validation_notes"]})

        est_usn5 = {
            "estimate_id": "e_usn5",
            "passport": {"unit_scale_rub": 1},
            "items": [
                {
                    "page": 1,
                    "row": 1,
                    "row_index": 0,
                    "row_type": "item",
                    "quantity": "1",
                    "unit_price_curr": "1000.00",
                    "total_price_curr": "1000.00",
                }
            ],
            "totals": [
                {"kind": "subtotal_no_vat", "amount": "1000.00", "label": "Итого без НДС"},
                {"kind": "input_vat_compensation", "amount": "100.00", "label": "Компенсация НДС при УСН"},
                {"kind": "subtotal_with_compensation", "amount": "1100.00", "label": "Итого с компенсацией НДС"},
                {"kind": "vat", "amount": "55.00", "rate": "5", "label": "НДС 5%"},
                {"kind": "grand_total", "amount": "1155.00", "label": "Всего по смете"},
            ],
        }
        v_usn5 = verify_estimate(est_usn5)
        self.assertEqual(v_usn5["tax_regime"], "usn_vat_5")
        self.assertEqual(v_usn5["validation_status"], "valid")

        est_usn0 = {
            "estimate_id": "e_usn0",
            "passport": {"unit_scale_rub": 1},
            "items": [
                {
                    "page": 1,
                    "row": 1,
                    "row_index": 0,
                    "row_type": "item",
                    "quantity": "1",
                    "unit_price_curr": "1000.00",
                    "total_price_curr": "1000.00",
                }
            ],
            "totals": [
                {"kind": "subtotal_no_vat", "amount": "1000.00", "label": "Итого без НДС"},
                {"kind": "input_vat_compensation", "amount": "120.00", "label": "Компенсация НДС при УСН"},
                {"kind": "grand_total", "amount": "1120.00", "label": "Всего по смете (НДС не облагается)"},
            ],
        }
        v_usn0 = verify_estimate(est_usn0)
        self.assertEqual(v_usn0["tax_regime"], "usn_no_vat_compensation")
        self.assertEqual(v_usn0["validation_status"], "valid")

        est_k = {
            "estimate_id": "e_k",
            "passport": {"unit_scale_rub": 1000},
            "items": [
                {
                    "page": 1,
                    "row": 1,
                    "row_index": 0,
                    "row_type": "item",
                    "quantity": "1",
                    "unit_price_curr": "100000.00",
                    "total_price_curr": "100000.00",
                }
            ],
            "totals": [{"kind": "grand_total", "amount": "100.00", "label": "Всего по смете"}],
        }
        v_k = verify_estimate(est_k)
        self.assertTrue(v_k["scale_thousand_detected"])
        self.assertEqual(v_k["validation_status"], "valid")

        whole_items = [
            {
                "page": 1,
                "row": i,
                "row_index": i,
                "row_type": "item",
                "quantity": "1",
                "unit_price_curr": "100.40",
                "total_price_curr": "100.00",
            }
            for i in range(5)
        ]
        v_whole = verify_estimate({"estimate_id": "e_w", "items": whole_items})
        self.assertTrue(v_whole["whole_ruble_mode"])
        self.assertEqual(v_whole["validation_status"], "valid")


if __name__ == "__main__":
    unittest.main()
