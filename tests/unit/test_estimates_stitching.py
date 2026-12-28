"""Stitching, row quality, separate weights, and seed.sql parity tests for estimates D12."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

import jsonschema

from adapters.extensions import DomainBlock, DomainDocument
from extensions.estimates import EstimateExtension
from extensions.estimates.engine.stitcher import stitch_estimate
from extensions.estimates.training.weights import (
    MANIFEST_FILE,
    WEIGHTS_FILE,
    load_classifier_weights,
)
from extensions.tz import TechnicalSpecExtension
from ops.scratch import Scratch

ROOT = Path(__file__).resolve().parents[2]


def _schema_validator() -> jsonschema.Draft202012Validator:
    schema = json.loads((ROOT / "extensions/estimates/schema.json").read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema)


class EstimatesStitchingAndWeightsTests(unittest.TestCase):
    def test_stitching_split_rows_dedup_orphan_gap_and_520_pages(self) -> None:
        def make_table(rows_data: list[list[str]]) -> dict:
            return {
                "rows": len(rows_data),
                "cols": len(rows_data[0]),
                "cells": [
                    {"row": r, "col": c, "text": txt} for r, row in enumerate(rows_data) for c, txt in enumerate(row)
                ],
            }

        hdr = ["№", "Шифр", "Наименование", "Ед. изм.", "Кол-во", "Цена", "Стоимость"]
        addr_p1 = {
            "v": 1,
            "space": "s",
            "rev": "r",
            "snap": "sn",
            "part": "p1",
            "ref": "r1",
            "selector": {"kind": "record", "path": ["1"]},
        }
        addr_p2 = {
            "v": 1,
            "space": "s",
            "rev": "r",
            "snap": "sn",
            "part": "p2",
            "ref": "r2",
            "selector": {"kind": "record", "path": ["2"]},
        }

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
                    table=make_table(
                        [
                            hdr,
                            ["1", "ФЕР01-01", "Разработка грунта", "м3", "", "", ""],
                        ]
                    ),
                ),
                DomainBlock(
                    "tbl2",
                    page=2,
                    role="table",
                    text="",
                    address=addr_p2,
                    table=make_table(
                        [
                            ["", "", "", "", "10", "50,00", "500,00"],
                            ["2", "ФЕР01-02", "Обратная засыпка", "м3", "5", "0,00", "0,00"],
                            ["", "", "В том числе НДС 22%", "", "", "", ""],
                        ]
                    ),
                ),
                DomainBlock(
                    "tbl2_dup",
                    page=2,
                    role="table",
                    text="",
                    address=addr_p2,
                    table=make_table(
                        [
                            ["", "", "", "", "", "", ""],
                            ["2", "ФЕР01-02", "Обратная засыпка", "м3", "5", "0,00", "0,00"],
                        ]
                    ),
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
                {
                    "row_index": 0,
                    "row_type": "item",
                    "page": 1,
                    "row": 1,
                    "name": "Обычная позиция",
                    "quantity": "1",
                    "unit_price_curr": "10",
                    "total_price_curr": "10",
                },
                {
                    "row_index": 1,
                    "row_type": "item",
                    "page": 5,
                    "row": 1,
                    "name": None,
                    "code": None,
                    "total_price_curr": "999,00",
                },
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
            big_rows.append(
                {
                    "row_index": p - 1,
                    "row_type": "item",
                    "page": p,
                    "row": 1,
                    "code": f"C{p}",
                    "name": f"Work {p}",
                    "total_price_curr": "10.00",
                }
            )
        big_rows.append(
            {
                "row_index": 519,
                "row_type": "item",
                "page": 520,
                "row": 1,
                "code": "C520",
                "name": "Split work",
                "address": addr_p1,
            }
        )
        big_rows.append(
            {
                "row_index": 520,
                "row_type": "item",
                "page": 521,
                "row": 1,
                "name": "",
                "total_price_curr": "42.00",
                "address": addr_p2,
            }
        )
        big_est = {"rows": big_rows, "items": [], "gaps": []}
        big_rep = stitch_estimate(big_est)
        self.assertEqual(len(big_rep["merged_split_rows"]), 1)
        self.assertEqual(len(big_est["items"]), 520)
        self.assertEqual(big_est["items"][-1]["source_addresses"], [addr_p1, addr_p2])
        self.assertEqual([r["row_index"] for r in big_est["rows"]], list(range(520)))

    def test_row_quality_invalid_status_separate_weights_and_seed_sql_ids(self) -> None:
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
                    table={
                        "rows": 1,
                        "cols": 2,
                        "cells": [{"row": 0, "col": 0, "text": "A"}, {"row": 0, "col": 1, "text": "B"}],
                    },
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

            (wdir / WEIGHTS_FILE).write_text('{"tampered": true}\n', encoding="utf-8")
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
