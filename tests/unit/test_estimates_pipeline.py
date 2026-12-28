"""Pipeline tests for estimates D12: trees, stitching, training, weights, and seed parity."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

import jsonschema

from adapters.extensions import DomainBlock, DomainDocument, DomainModelArtifact
from extensions.estimates import EstimateExtension, export_training_dataset
from extensions.estimates.training import LinearMultiClassHead
from ops.scratch import Scratch

ROOT = Path(__file__).resolve().parents[2]


def _schema_validator() -> jsonschema.Draft202012Validator:
    schema = json.loads((ROOT / "extensions/estimates/schema.json").read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema)


class EstimatesPipelineTests(unittest.TestCase):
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
            [
                "1",
                "ФЕР08-01",
                "Монтаж кабеля",
                "100 м",
                "2",
                "100,00",
                "1,0",
                "200,00",
                "5,0",
                "120,00",
                "80,00",
                "50,00",
                "1000,00",
                "45,5",
                "По проекту",
            ],
            ["", "ТЦ_101", "Материальный ресурс ВВГнг", "м", "200", "", "", "", "", "", "", "", "400,00", "", ""],
            ["", "", "Итого по подразделу 1.1", "", "", "", "", "", "", "", "", "", "1000,00", "", ""],
            ["", "", "Подраздел 1.2. Заземление", "", "", "", "", "", "", "", "", "", "", "", ""],
            [
                "2",
                "ФЕР08-02",
                "Контур заземления",
                "шт",
                "1",
                "500,00",
                "1,0",
                "500,00",
                "1,0",
                "200,00",
                "100,00",
                "70,00",
                "500,00",
                "12,0",
                "",
            ],
            ["", "", "Итого по подразделу 1.2", "", "", "", "", "", "", "", "", "", "500,00", "", ""],
            ["", "", "Итого по разделу 1", "", "", "", "", "", "", "", "", "", "1500,00", "", ""],
            ["", "", "Итого без НДС", "", "", "", "", "", "", "", "", "", "1500,00", "", ""],
            ["", "", "Всего по смете с учетом НДС", "", "", "", "", "", "", "", "", "", "1830,00", "", ""],
            ["", "", "В том числе НДС 22%", "", "", "", "", "", "", "", "", "", "330,00", "", ""],
            ["", "", "Возвратные суммы", "", "", "", "", "", "", "", "", "", "99,00", "", ""],
        ]
        cells = [{"row": r, "col": c, "text": txt} for r, row in enumerate(raw_rows) for c, txt in enumerate(row)]
        doc = DomainDocument(
            doc_id="wide_tree",
            family_id="fam_wide",
            cohort="train",
            blocks=(
                DomainBlock("t0", page=1, role="title", text="Локальный сметный расчет № 42 (ФСНБ-2022)"),
                DomainBlock(
                    "tbl",
                    page=1,
                    role="table",
                    text="",
                    table={"rows": len(raw_rows), "cols": len(headers), "cells": cells},
                ),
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
                    {
                        "text": "Кабель ВВГ",
                        "features": {"has_qty": 1.0, "has_price": 1.0, "has_total": 1.0},
                        "label": "item",
                    },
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
                    {
                        "text": "Провод ПВС",
                        "features": {"has_qty": 1.0, "has_price": 1.0, "has_total": 1.0},
                        "label": "item",
                    },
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


if __name__ == "__main__":
    unittest.main()
