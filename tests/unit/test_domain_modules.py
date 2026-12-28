"""Tests for neutral D12 extension SDK and detached extensions/{estimates,tz}."""

from __future__ import annotations

import ast
import json
import unittest
from decimal import Decimal
from pathlib import Path

import jsonschema

from adapters.extensions import (
    DomainBlock,
    DomainDocument,
    DomainOrchestrator,
    NumericObservation,
)
from extensions.estimates import EstimateExtension
from extensions.tz import TechnicalSpecExtension
from tools.eval.domain_eval import evaluate_domain_module

ROOT = Path(__file__).resolve().parents[2]


def _estimate_header_table() -> dict:
    return {
        "rows": 2,
        "cols": 5,
        "cells": [
            {"row": 0, "col": 0, "text": "№"},
            {"row": 0, "col": 1, "text": "Наименование работ"},
            {"row": 0, "col": 2, "text": "Кол-во"},
            {"row": 0, "col": 3, "text": "Цена"},
            {"row": 0, "col": 4, "text": "Стоимость"},
            {"row": 1, "col": 0, "text": "1"},
            {"row": 1, "col": 1, "text": "Монтаж щита"},
            {"row": 1, "col": 2, "text": "2"},
            {"row": 1, "col": 3, "text": "100,00"},
            {"row": 1, "col": 4, "text": "200,00"},
        ],
    }


def _detached_body_table(row_id: str, qty: str, price: str, total: str) -> dict:
    return {
        "rows": 1,
        "cols": 5,
        "cells": [
            {"row": 0, "col": 0, "text": row_id},
            {"row": 0, "col": 1, "text": f"Позиция {row_id}"},
            {"row": 0, "col": 2, "text": qty},
            {"row": 0, "col": 3, "text": price},
            {"row": 0, "col": 4, "text": total},
        ],
    }


class DomainExtensionsTests(unittest.TestCase):
    def test_zero_regex_hardcoding_and_clean_schemas(self) -> None:
        check_paths = [
            *sorted((ROOT / "extensions/estimates").rglob("*.py")),
            *sorted((ROOT / "extensions/tz").rglob("*.py")),
            ROOT / "adapters/extensions/structural.py",
        ]
        for mod_path in check_paths:
            src = mod_path.read_text(encoding="utf-8")
            self.assertNotIn("re.compile", src, mod_path)
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotEqual(alias.name, "re", mod_path)
                elif isinstance(node, ast.ImportFrom):
                    self.assertNotEqual((node.module or "").split(".")[0], "re", mod_path)

        # Dynamically verify standard D12 contract for every extension directory.
        ext_dirs = sorted(
            p for p in (ROOT / "extensions").iterdir() if p.is_dir() and not p.name.startswith(("__", "."))
        )
        self.assertGreaterEqual(len(ext_dirs), 3)
        for ext_dir in ext_dirs:
            name = ext_dir.name
            for required_file in ("README.md", "__init__.py", "schema.json", "model.json", "seed.sql"):
                self.assertTrue((ext_dir / required_file).is_file(), f"missing {name}/{required_file}")
            schema = json.loads((ext_dir / "schema.json").read_text(encoding="utf-8"))
            jsonschema.Draft202012Validator.check_schema(schema)
            model = json.loads((ext_dir / "model.json").read_text(encoding="utf-8"))
            self.assertIn("weights", model, name)
            self.assertIn("weights_dir", model, name)

    def test_estimates_520_pages_multi_estimate_shuffled_detached_headers(self) -> None:
        blocks: list[DomainBlock] = []
        # Shuffled pages: logical page 2 placed physically before logical page 1.
        blocks.append(
            DomainBlock(
                "t2",
                page=1,
                logical_page=2,
                role="table",
                text="",
                table=_detached_body_table("2", "3", "50,00", "160,00"),
            )
        )
        blocks.append(DomainBlock("t1_title", page=2, logical_page=1, role="title", text="Локальная смета № 101"))
        blocks.append(
            DomainBlock("t1_hdr", page=2, logical_page=1, role="table", text="", table=_estimate_header_table())
        )

        for p in range(3, 519):
            blocks.append(
                DomainBlock(
                    f"b{p}",
                    page=p,
                    logical_page=p,
                    role="table",
                    text="",
                    table=_detached_body_table(str(p), "1", "10,00", "10,00"),
                )
            )

        # Second estimate inside the same file.
        blocks.append(DomainBlock("t2_title", page=519, logical_page=519, role="title", text="Объектная смета № 202"))
        blocks.append(
            DomainBlock("t2_hdr", page=519, logical_page=519, role="table", text="", table=_estimate_header_table())
        )
        blocks.append(
            DomainBlock(
                "t2_vat",
                page=520,
                logical_page=520,
                role="footnote",
                text="В том числе НДС 20%",
                numbers=(NumericObservation("20", Decimal("20"), "%"),),
            )
        )

        doc = DomainDocument(doc_id="big_est", blocks=tuple(blocks), family_id="fam_est_val", cohort="validation")
        ext = EstimateExtension()
        res = ext.analyze(doc)
        self.assertEqual(res.stats["pages_seen"], 520)
        self.assertTrue(res.stats["reordered_pages"])
        self.assertEqual(res.stats["estimates_found"], 2)
        self.assertGreaterEqual(res.stats["detached_headers_linked"], 517)
        self.assertEqual(res.entities[1]["tax_rate"], "20")
        self.assertTrue(any(c["kind"] == "row_product_mismatch" for c in res.conflicts))

        est_validator = jsonschema.Draft202012Validator(
            json.loads((ROOT / "extensions/estimates/schema.json").read_text(encoding="utf-8"))
        )
        for est in res.entities:
            est_validator.validate(est)

        eval_rep = evaluate_domain_module(ext, [(doc, {"entity_count": 2, "conflict_count": 1})])
        self.assertEqual(eval_rep["entity_exact_match_rate"], 1.0)
        self.assertEqual(eval_rep["conflict_recall"], 1.0)

        old_sha = ext.model.sha256
        ext.tune(
            [{"family_id": "fam_est", "cohort": "train", "column_role_tokens": {"total": "итоговая"}}],
            new_version="1.1.0",
        )
        self.assertNotEqual(ext.model.sha256, old_sha)
        with self.assertRaisesRegex(ValueError, "domain_cohort_leak"):
            ext.tune([{"family_id": "fam_hold", "cohort": "holdout"}], new_version="1.2.0")

    def test_estimates_headerless_decimal_discovery_and_escalation(self) -> None:
        # Table with NO header text at all -> discovered purely by Decimal a*b == c!
        headerless = {
            "rows": 2,
            "cols": 4,
            "cells": [
                {"row": 0, "col": 0, "text": "Кабель"},
                {"row": 0, "col": 1, "text": "3"},
                {"row": 0, "col": 2, "text": "100,00"},
                {"row": 0, "col": 3, "text": "300,00"},
                {"row": 1, "col": 0, "text": "Лоток"},
                {"row": 1, "col": 1, "text": "5"},
                {"row": 1, "col": 2, "text": "40,00"},
                {"row": 1, "col": 3, "text": "200,00"},
            ],
        }
        # Ambiguous table with only text -> escalates to agent_resolver!
        unknown = {
            "rows": 1,
            "cols": 2,
            "cells": [{"row": 0, "col": 0, "text": "X"}, {"row": 0, "col": 1, "text": "Y"}],
        }
        doc = DomainDocument(
            doc_id="infer_test",
            blocks=(
                DomainBlock("hless", page=1, role="table", text="", table=headerless),
                DomainBlock("unk", page=2, role="table", text="", table=unknown),
            ),
            family_id="fam_inf",
            cohort="train",
        )
        ext = EstimateExtension()
        res_no_agent = ext.analyze(doc)
        self.assertEqual(len(res_no_agent.entities), 1)
        self.assertEqual(len(res_no_agent.entities[0]["items"]), 2)
        self.assertEqual(len(res_no_agent.escalations), 1)
        self.assertTrue(any(g["reason"] == "unresolved_table_header" for g in res_no_agent.gaps))

        res_with_agent = ext.analyze(
            doc,
            agent_resolver=lambda esc: {"column_map": {0: "name", 1: "total"}, "confidence": 0.9},
        )
        self.assertFalse(any(g["reason"] == "unresolved_table_header" for g in res_with_agent.gaps))
        self.assertEqual(len(res_with_agent.entities[0]["items"]), 3)

    def test_tz_extension_uses_db_numeric_observations_and_orchestrator(self) -> None:
        doc = DomainDocument(
            doc_id="tz_1",
            family_id="fam_tz",
            cohort="validation",
            blocks=(
                DomainBlock(
                    "p1",
                    page=1,
                    role="paragraph",
                    text="Шкаф управления ВРУ-1, IP54, ГОСТ Р 51321-2007",
                    address={"part": "p1", "ref": "row1"},
                    numbers=(
                        NumericObservation("15", Decimal("15"), "кВт"),
                        NumericObservation("600", Decimal("600"), "мм", dimension_group=1),
                        NumericObservation("400", Decimal("400"), "мм", dimension_group=1),
                        NumericObservation("2", Decimal("2"), "шт."),
                    ),
                ),
                DomainBlock(
                    "tbl1",
                    page=2,
                    role="table",
                    text="",
                    address={"part": "p2", "ref": "tbl1"},
                    table={
                        "rows": 2,
                        "cols": 2,
                        "cells": [
                            {"row": 0, "col": 0, "text": "Наименование"},
                            {"row": 0, "col": 1, "text": "Параметры"},
                            {"row": 1, "col": 0, "text": "Насос центробежный НЦ-40"},
                            {"row": 1, "col": 1, "text": "1,6 МПа, 7,5 кВт, 380 В"},
                        ],
                    },
                    numbers=(
                        NumericObservation("1,6", Decimal("1.6"), "МПа"),
                        NumericObservation("7,5", Decimal("7.5"), "кВт"),
                    ),
                ),
            ),
        )
        orch = DomainOrchestrator()
        orch.register(EstimateExtension())
        orch.register(TechnicalSpecExtension())
        self.assertEqual(orch.list_families(), ("estimates_domain", "tz_domain"))

        tz_res = orch.run("tz_domain", doc)
        self.assertEqual(tz_res.stats["equipment_count"], 2)
        first = tz_res.entities[0]
        self.assertEqual(first["parameters"]["power_kw"], "15")
        self.assertEqual(first["parameters"]["dimensions_mm"], "600×400")
        self.assertEqual(first["parameters"]["quantity"], "2")
        self.assertEqual(first["parameters"]["rating"], "IP54")
        self.assertEqual(first["parameters"]["standard"], "ГОСТ Р 51321-2007")
        self.assertEqual(first["source_address"], {"part": "p1", "ref": "row1"})

        tz_validator = jsonschema.Draft202012Validator(
            json.loads((ROOT / "extensions/tz/schema.json").read_text(encoding="utf-8"))
        )
        for item in tz_res.entities:
            tz_validator.validate(item)

        second = tz_res.entities[1]
        self.assertEqual(second["parameters"]["pressure_mpa"], "1,6")
        tuned = orch.tune(
            "tz_domain",
            [{"family_id": "fam_tz_train", "cohort": "train", "equipment_tokens": ["реле"]}],
            new_version="1.1.0",
        )
        self.assertIn("реле", tuned.weights["equipment_tokens"])


if __name__ == "__main__":
    unittest.main()
