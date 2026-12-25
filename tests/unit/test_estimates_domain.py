"""Unit tests for the universal estimates D12 domain module (Agelto DB-aligned, crutch-free schema)."""
from __future__ import annotations

from decimal import Decimal
import hashlib
import json
from pathlib import Path
import unittest

import jsonschema

from adapters.extensions import DomainBlock, DomainDocument, DomainModelArtifact
from extensions.estimates import (
    EstimateExtension,
    canonical_unit_base,
    export_training_dataset,
    normalize_unit,
    verify_estimate,
)
from extensions.estimates.training import LinearMultiClassHead
from extensions.estimates.verification import (
    check_dual_rounding_equation,
    inspect_bim_rim_column_swap,
    resolve_authoritative_grand_total,
)
from ops.scratch import Scratch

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

    def test_multilevel_sections_wide_columns_resources_and_nested_totals(self) -> None:
        # 15-column table: 13 recognized roles + 2 arbitrary custom columns ("Масса, кг", "Примечание")
        headers = [
            "№",
            "Шифр",
            "Наименование работ и затрат",
            "Ед. изм.",
            "Количество",
            "Цена в базисном уровне",
            "Коэффициенты",
            "Всего в баз. ценах",
            "Индекс",
            "ФОТ",
            "НР, руб.",
            "СП, руб.",
            "Стоимость, руб.",
            "Масса, кг",
            "Примечание",
        ]
        raw_rows = [
            headers,
            ["", "", "Глава 2. Основные объекты", "", "", "", "", "", "", "", "", "", "", "", ""],
            ["", "", "Раздел 1. Электромонтаж", "", "", "", "", "", "", "", "", "", "", "", ""],
            ["", "", "Подраздел 1.1. Кабельные линии", "", "", "", "", "", "", "", "", "", "", "", ""],
            ["1", "ФЕР08-01", "Монтаж кабеля", "100 м", "2", "100,00", "1,0", "200,00", "5,0", "120,00", "80,00", "50,00", "1000,00", "45,5", "По проекту"],
            ["", "ТЦ_101", "Материальный ресурс ВВГнг", "м", "200", "", "", "", "", "", "", "", "400,00", "", ""],
            ["", "", "Итого по подразделу 1.1", "", "", "", "", "", "", "", "", "", "1000,00", "", ""],
            ["", "", "Подраздел 1.2. Заземление", "", "", "", "", "", "", "", "", "", "", "", ""],
            ["2", "ФЕР08-02", "Контур заземления", "шт", "1", "500,00", "1,0", "500,00", "1,0", "200,00", "100,00", "70,00", "500,00", "12,0", ""],
            ["", "", "Итого по подразделу 1.2", "", "", "", "", "", "", "", "", "", "500,00", "", ""],
            ["", "", "Итого по разделу 1", "", "", "", "", "", "", "", "", "", "1500,00", "", ""],
            ["", "", "Итого без НДС", "", "", "", "", "", "", "", "", "", "1500,00", "", ""],
            ["", "", "Всего по смете с учетом НДС", "", "", "", "", "", "", "", "", "", "1830,00", "", ""],
            ["", "", "В том числе НДС 22%", "", "", "", "", "", "", "", "", "", "330,00", "", ""],
            ["", "", "Возвратные суммы", "", "", "", "", "", "", "", "", "", "99,00", "", ""],
        ]
        cells = [
            {"row": r, "col": c, "text": txt}
            for r, row in enumerate(raw_rows)
            for c, txt in enumerate(row)
        ]
        doc = DomainDocument(
            doc_id="wide_tree",
            family_id="fam_wide",
            cohort="train",
            blocks=(
                DomainBlock("t0", page=1, role="title", text="Локальный сметный расчет № 42 (ФСНБ-2022)"),
                DomainBlock("tbl", page=1, role="table", text="", table={"rows": len(raw_rows), "cols": len(headers), "cells": cells}),
            ),
        )
        ext = EstimateExtension()
        res = ext.analyze(doc)
        self.assertEqual(len(res.entities), 1)
        est = res.entities[0]
        _schema_validator().validate(est)

        # Columns: all 15 recorded, last 2 preserved as role=None (custom)
        self.assertEqual(len(est["columns"]), 15)
        self.assertIsNone(est["columns"][13]["role"])
        self.assertEqual(est["columns"][13]["header_text"], "Масса, кг")
        self.assertEqual(est["columns"][14]["header_text"], "Примечание")

        # Multi-level section tree: Chapter -> Section -> 2 Subsections
        self.assertEqual(len(est["sections"]), 4)
        chap, sec, sub1, sub2 = est["sections"]
        self.assertEqual(chap["depth"], 1)
        self.assertEqual(chap["number"], "2")
        self.assertEqual(sec["parent_id"], chap["section_id"])
        self.assertEqual(sec["depth"], 2)
        self.assertEqual(sub1["parent_id"], sec["section_id"])
        self.assertEqual(sub1["depth"], 3)
        self.assertEqual(sub1["heading_path"], [chap["title"], sec["title"], sub1["title"]])
        self.assertEqual(sub2["parent_id"], sec["section_id"])
        # Parent section rollup sums both descendant subsections (1000 + 500 = 1500)
        self.assertEqual(sec["declared_subtotal"], "1500.00")
        self.assertEqual(sec["computed_subtotal"], "1500.00")

        # Full row stream vs items slice
        self.assertGreater(len(est["rows"]), len(est["items"]))
        self.assertEqual(len(est["items"]), 2)
        self.assertTrue(any(r["row_type"] == "resource_row" for r in est["rows"]))

        # Wide item fields, extra_columns, nr_sp, and nested resource
        it0 = est["items"][0]
        self.assertEqual(it0["unit_base"], "м")
        self.assertEqual(it0["unit_multiplier"], "100")
        self.assertEqual(it0["total_price_curr"], "1000,00")
        self.assertEqual(it0["extra_columns"], {"col_13": "45,5", "col_14": "По проекту"})
        self.assertEqual(it0["attributes"]["nr_sp"]["fot_curr"], "120,00")
        self.assertEqual(it0["attributes"]["nr_sp"]["nr_amount"], "80,00")
        self.assertEqual(it0["attributes"]["nr_sp"]["sp_amount"], "50,00")
        self.assertEqual(len(it0["resources"]), 1)
        self.assertEqual(it0["resources"][0]["resource_type"], "material")
        self.assertEqual(it0["resources"][0]["code"], "ТЦ_101")

        # Hierarchical footer totals ("В том числе НДС 22%" parent_id -> "Всего по смете")
        self.assertEqual(est["total_amount"], "1830.00")
        self.assertEqual(est["tax_regime"], "osno_vat_22")
        self.assertEqual(est["tax_rate"], "22")
        gt_node = next(t for t in est["totals"] if t["kind"] == "grand_total")
        vat_node = next(t for t in est["totals"] if t["kind"] == "vat")
        self.assertEqual(vat_node["parent_id"], gt_node["node_id"])
        self.assertEqual(vat_node["amount"], "330.00")
        self.assertTrue(any(t["kind"] == "returnable_informational" for t in est["totals"]))
        self.assertEqual(est["validation_status"], "valid")

    def test_estimate_as_printed_preserves_printed_error(self) -> None:
        table = {
            "rows": 4,
            "cols": 5,
            "cells": [
                {"row": 0, "col": 0, "text": "№"},
                {"row": 0, "col": 1, "text": "Наименование работ"},
                {"row": 0, "col": 2, "text": "Кол-во"},
                {"row": 0, "col": 3, "text": "Цена"},
                {"row": 0, "col": 4, "text": "Стоимость"},
                {"row": 1, "col": 0, "text": "1"},
                {"row": 1, "col": 1, "text": "Монтаж"},
                {"row": 1, "col": 2, "text": "2"},
                {"row": 1, "col": 3, "text": "500,00"},
                {"row": 1, "col": 4, "text": "1050,00"},
                {"row": 2, "col": 0, "text": "2"},
                {"row": 2, "col": 1, "text": "Исключить старый кабель"},
                {"row": 2, "col": 2, "text": "1"},
                {"row": 2, "col": 3, "text": "50,00"},
                {"row": 2, "col": 4, "text": "50,00"},
            ],
        }
        doc = DomainDocument(
            doc_id="est_printed",
            family_id="fam_p",
            cohort="train",
            blocks=(DomainBlock("tbl", page=1, role="table", text="", table=table),),
        )
        res = EstimateExtension().analyze(doc)
        est = res.entities[0]
        _schema_validator().validate(est)
        self.assertEqual(est["items"][0]["total_price_curr"], "1050,00")
        self.assertTrue(est["items"][1]["is_deductible"])
        self.assertEqual(est["validation_status"], "arithmetic_discrepancy_flagged")
        self.assertTrue(any(n["code"] == "row_product_mismatch" for n in est["validation_notes"]))

    def test_classifier_training_persistence_guard_and_dataset_export(self) -> None:
        ext = EstimateExtension()
        old_sha = ext.model.sha256

        examples = [
            {
                "family_id": "fam_train_1",
                "cohort": "train",
                "column_examples": [
                    {"text": "Шифровка ресурса", "col_type": "text", "label": "code"},
                    {"text": "Ставка за м3", "col_type": "numeric", "label": "price"},
                ],
                "row_examples": [
                    {"text": "Этап работ монтажных", "features": {"text_only": 1.0}, "label": "section_header"},
                    {"text": "Кабель ВВГ", "features": {"has_qty": 1.0, "has_price": 1.0, "has_total": 1.0}, "label": "item"},
                ],
                "total_examples": [
                    {"text": "Итогово к перечислению", "has_rate": False, "label": "grand_total"},
                    {"text": "Спецналог 22%", "has_rate": True, "label": "vat"},
                ],
            },
            {
                "family_id": "fam_train_2",
                "cohort": "development",
                "column_examples": [
                    {"text": "Шифровка позиции", "col_type": "text", "label": "code"},
                    {"text": "Ставка расценки", "col_type": "numeric", "label": "price"},
                ],
                "row_examples": [
                    {"text": "Этап работ пусковых", "features": {"text_only": 1.0}, "label": "section_header"},
                    {"text": "Провод ПВС", "features": {"has_qty": 1.0, "has_price": 1.0, "has_total": 1.0}, "label": "item"},
                ],
                "total_examples": [
                    {"text": "Итогово по договору", "has_rate": False, "label": "grand_total"},
                    {"text": "Спецналог 5%", "has_rate": True, "label": "vat"},
                ],
            },
        ]

        tuned = ext.tune(examples, new_version="2.1.0")
        self.assertNotEqual(tuned.sha256, old_sha)

        cw = tuned.weights["classifier_weights"]
        col_head = LinearMultiClassHead.from_dict(cw["column_role_classifier"])
        row_head = LinearMultiClassHead.from_dict(cw["row_type_classifier"])
        tot_head = LinearMultiClassHead.from_dict(cw["total_kind_classifier"])
        self.assertEqual(col_head.predict("Шифровка изделия", {"col_type:text": 1.0})[0], "code")
        self.assertEqual(row_head.predict("Этап работ сетевых", {"text_only": 1.0})[0], "section_header")
        self.assertEqual(tot_head.predict("Итогово по счету", {"has_rate": 0.0})[0], "grand_total")

        with Scratch() as folder:
            model_file = Path(folder) / "model.json"
            tuned.to_json_file(model_file)
            reloaded = DomainModelArtifact.from_json_file(model_file)
            self.assertEqual(reloaded.sha256, tuned.sha256)

            ds_dir = Path(folder) / "dataset"
            manifest = export_training_dataset(examples, ds_dir)
            self.assertEqual(manifest["schema"], "estimates-training-dataset/1")
            self.assertEqual(manifest["families"], ["fam_train_1", "fam_train_2"])
            for fname, meta in manifest["files"].items():
                raw = (ds_dir / fname).read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), meta["sha256"])
                self.assertEqual(len(raw), meta["bytes"])

            for bad_cohort in ("holdout", "regression", "unknown"):
                with self.assertRaisesRegex(ValueError, "domain_cohort_leak"):
                    ext.tune([{"family_id": "fam_leak", "cohort": bad_cohort}], new_version="9.0.0")
                with self.assertRaisesRegex(ValueError, "domain_cohort_leak"):
                    export_training_dataset([{"family_id": "fam_leak", "cohort": bad_cohort}], ds_dir / bad_cohort)
            with self.assertRaisesRegex(ValueError, "domain_family_conflict"):
                ext.tune(
                    [
                        {"family_id": "fam_dup", "cohort": "train"},
                        {"family_id": "fam_dup", "cohort": "development"},
                    ],
                    new_version="9.0.1",
                )

    def test_stitching_split_rows_dedup_orphan_gap_and_520_pages(self) -> None:
        from extensions.estimates.engine.stitcher import stitch_estimate

        def make_table(rows_data: list[list[str]]) -> dict:
            return {
                "rows": len(rows_data),
                "cols": len(rows_data[0]),
                "cells": [
                    {"row": r, "col": c, "text": txt}
                    for r, row in enumerate(rows_data)
                    for c, txt in enumerate(row)
                ],
            }

        hdr = ["№", "Шифр", "Наименование", "Ед. изм.", "Кол-во", "Цена", "Стоимость"]
        addr_p1 = {"v": 1, "space": "s", "rev": "r", "snap": "sn", "part": "p1", "ref": "r1", "selector": {"kind": "record", "path": ["1"]}}
        addr_p2 = {"v": 1, "space": "s", "rev": "r", "snap": "sn", "part": "p2", "ref": "r2", "selector": {"kind": "record", "path": ["2"]}}

        doc = DomainDocument(
            doc_id="stitch_doc",
            family_id="fam_stitch",
            cohort="train",
            blocks=(
                DomainBlock("t0", page=1, role="title", text="Локальная смета № 77"),
                DomainBlock(
                    "tbl1",
                    page=1,
                    role="table",
                    text="",
                    address=addr_p1,
                    table=make_table([
                        hdr,
                        ["1", "ФЕР01-01", "Разработка грунта", "м3", "", "", ""],
                    ]),
                ),
                DomainBlock(
                    "tbl2",
                    page=2,
                    role="table",
                    text="",
                    address=addr_p2,
                    table=make_table([
                        ["", "", "", "", "10", "50,00", "500,00"],
                        ["2", "ФЕР01-02", "Обратная засыпка", "м3", "5", "0,00", "0,00"],
                        ["", "", "В том числе НДС 22%", "", "", "", ""],
                    ]),
                ),
                DomainBlock(
                    "tbl2_dup",
                    page=2,
                    role="table",
                    text="",
                    address=addr_p2,
                    table=make_table([
                        ["", "", "", "", "", "", ""],
                        ["2", "ФЕР01-02", "Обратная засыпка", "м3", "5", "0,00", "0,00"],
                    ]),
                ),
            ),
        )
        res = EstimateExtension().analyze(doc)
        est = res.entities[0]
        _schema_validator().validate(est)

        # Dedup dropped the repeated row; split row stitched across p1->p2 keeping both addresses.
        self.assertEqual(len(est["stitch_report"]["dropped_duplicates"]), 1)
        self.assertEqual(len(est["stitch_report"]["merged_split_rows"]), 1)
        self.assertEqual(len(est["items"]), 2)
        it0 = est["items"][0]
        self.assertEqual(it0["name"], "Разработка грунта")
        self.assertEqual(it0["quantity"], "10")
        self.assertEqual(it0["total_price_curr"], "500,00")
        self.assertEqual(it0["source_addresses"], [addr_p1, addr_p2])
        self.assertEqual(it0["cell_states"]["qty"], "present")
        self.assertEqual(it0["cell_states"]["total"], "present")

        # Strict 0 vs "" vs absent preservation.
        it1 = est["items"][1]
        self.assertEqual(it1["unit_price_curr"], "0,00")
        self.assertEqual(it1["cell_states"]["price"], "zero")
        self.assertEqual(it1["cell_states"]["total"], "zero")
        self.assertEqual(it1["cell_states"]["price_base"], "absent")

        # Percentage-only footer row has amount=None and rate="22".
        vat_node = next(t for t in est["totals"] if t["kind"] == "vat")
        self.assertIsNone(vat_node["amount"])
        self.assertEqual(vat_node["rate"], "22")
        self.assertEqual(vat_node["source_node_id"], vat_node["node_id"])

        # Unmatched orphan numeric row becomes an explicit gap without merging.
        orphan_est = {
            "rows": [
                {"row_index": 0, "row_type": "item", "page": 1, "row": 1, "name": "Обычная позиция", "quantity": "1", "unit_price_curr": "10", "total_price_curr": "10"},
                {"row_index": 1, "row_type": "item", "page": 5, "row": 1, "name": None, "code": None, "total_price_curr": "999,00"},
            ],
            "items": [],
            "gaps": [],
        }
        rep = stitch_estimate(orphan_est)
        self.assertEqual(len(rep["unmatched_incomplete"]), 1)
        self.assertTrue(any(g["reason"] == "orphan_numbers_unmatched" for g in orphan_est["gaps"]))

        # Verify monotonic row_index & split stitching at 520-page scale.
        big_rows = []
        for p in range(1, 520):
            big_rows.append({"row_index": p - 1, "row_type": "item", "page": p, "row": 1, "code": f"C{p}", "name": f"Work {p}", "total_price_curr": "10.00"})
        big_rows.append({"row_index": 519, "row_type": "item", "page": 520, "row": 1, "code": "C520", "name": "Split work", "address": addr_p1})
        big_rows.append({"row_index": 520, "row_type": "item", "page": 521, "row": 1, "name": "", "total_price_curr": "42.00", "address": addr_p2})
        big_est = {"rows": big_rows, "items": [], "gaps": []}
        big_rep = stitch_estimate(big_est)
        self.assertEqual(len(big_rep["merged_split_rows"]), 1)
        self.assertEqual(len(big_est["items"]), 520)
        self.assertEqual(big_est["items"][-1]["source_addresses"], [addr_p1, addr_p2])
        self.assertEqual([r["row_index"] for r in big_est["rows"]], list(range(520)))

    def test_row_quality_invalid_status_separate_weights_and_seed_sql_ids(self) -> None:
        from extensions.estimates.training.weights import MANIFEST_FILE, WEIGHTS_FILE, load_classifier_weights
        from extensions.tz import TechnicalSpecExtension
        import re

        # 1) Row quality populated only on anomalous row; clean row has quality=None.
        bad_tbl = {
            "rows": 3,
            "cols": 5,
            "cells": [
                {"row": 0, "col": 0, "text": "№"},
                {"row": 0, "col": 1, "text": "Наименование"},
                {"row": 0, "col": 2, "text": "Кол-во"},
                {"row": 0, "col": 3, "text": "Цена"},
                {"row": 0, "col": 4, "text": "Стоимость"},
                {"row": 1, "col": 0, "text": "1"},
                {"row": 1, "col": 1, "text": "Чистая строка"},
                {"row": 1, "col": 2, "text": "2"},
                {"row": 1, "col": 3, "text": "50,00"},
                {"row": 1, "col": 4, "text": "100,00"},
                {"row": 2, "col": 0, "text": "2"},
                {"row": 2, "col": 1, "text": "Ошибка"},
                {"row": 2, "col": 2, "text": "2"},
                {"row": 2, "col": 3, "text": "50,00"},
                {"row": 2, "col": 4, "text": "150,00"},
            ],
        }
        doc = DomainDocument(
            doc_id="q_doc",
            family_id="fam_q",
            cohort="train",
            blocks=(DomainBlock("tbl", page=1, role="table", text="", table=bad_tbl),),
        )
        est = EstimateExtension().analyze(doc).entities[0]
        _schema_validator().validate(est)
        self.assertIsNone(est["items"][0]["quality"])
        self.assertIn("row_product_mismatch", est["items"][1]["quality"]["validator"]["reasons"])

        # 2) Severe unresolved loss marks estimate as invalid.
        inv_doc = DomainDocument(
            doc_id="inv_doc",
            family_id="fam_inv",
            cohort="train",
            blocks=(
                DomainBlock("t0", page=1, role="title", text="Локальная смета № 99"),
                DomainBlock(
                    "unk",
                    page=1,
                    role="table",
                    text="",
                    table={"rows": 1, "cols": 2, "cells": [{"row": 0, "col": 0, "text": "A"}, {"row": 0, "col": 1, "text": "B"}]},
                ),
            ),
        )
        inv_est = EstimateExtension().analyze(inv_doc).entities[0]
        _schema_validator().validate(inv_est)
        self.assertEqual(inv_est["validation_status"], "invalid")

        # 3) Separate weights_dir persistence + tamper fail-closed check.
        with Scratch() as folder:
            wdir = Path(folder) / "ext_weights"
            ext = EstimateExtension()
            tuned = ext.tune(
                [
                    {
                        "family_id": "fam_w1",
                        "cohort": "development",
                        "column_examples": [{"text": "Шифровка кода", "col_type": "text", "label": "code"}],
                    }
                ],
                new_version="2.2.0",
                weights_dir=wdir,
            )
            self.assertEqual(tuned.weights_dir, str(wdir))
            self.assertTrue((wdir / MANIFEST_FILE).is_file())
            self.assertEqual(tuned.weights["classifier_weights"]["column_role_classifier"]["tokens"], {})
            loaded_cw = load_classifier_weights(wdir)
            self.assertTrue(loaded_cw["column_role_classifier"]["tokens"])

            reloaded_ext = EstimateExtension(model=tuned)
            col_head, _, _ = reloaded_ext._heads()
            self.assertTrue(col_head.is_trained())

            (wdir / WEIGHTS_FILE).write_text("{\"tampered\": true}\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "weights_integrity_mismatch"):
                reloaded_ext._heads()

        # 4) Rust unidock_model::id compatibility + seed.sql canonical JSON parity.
        id_re = re.compile(r"^[A-Za-z0-9_-]{1,160}$")
        for mod_dir, ext_obj in (
            ("estimates", EstimateExtension()),
            ("tz", TechnicalSpecExtension()),
        ):
            d = ext_obj.descriptor
            for fld in (d.family, d.version, d.rules_version, d.result_schema):
                self.assertRegex(fld, id_re, f"{mod_dir}: invalid id {fld!r}")
            seed_sql = (ROOT / f"extensions/{mod_dir}/seed.sql").read_text(encoding="utf-8")
            expected_payload = (
                f'["d12-ext/1","{d.family}","{d.version}","domain_module","{d.rules_version}","{d.result_schema}",'
                f'{{"domain":"{mod_dir}","narrowing_only":true}}]'
            )
            self.assertEqual(seed_sql.count(expected_payload), 2, f"{mod_dir}/seed.sql digest payload mismatch")
            self.assertIn(f"'{d.rules_version}'", seed_sql)
            self.assertIn(f"'{d.result_schema}'", seed_sql)


if __name__ == "__main__":
    unittest.main()
