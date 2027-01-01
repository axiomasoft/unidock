"""Synthetic regressions for offline corpus accounting. No document or network access."""

import unittest
from collections import Counter
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from benchmarks.corpus.snapshot_sheet_builder import _collect_records, normalize_float_lexeme
from benchmarks.ocr import ocr_summary_agent as escalation
from benchmarks.ocr import ruled_tables
from benchmarks.ocr.ocr_fields import score
from benchmarks.office.readers import drawing
from ops.scratch import Scratch


class BenchmarkContracts(unittest.TestCase):
    def test_numeric_display_does_not_replace_the_exact_cache_value(self):
        lexemes = ["156252.88999999998", "1.6244000000000001E-2", "1.234567890123456789e2", "0"]
        cells = {
            f"A{i}": {"type": "n", "cache": {"state": "present", "lexeme": value}} for i, value in enumerate(lexemes, 1)
        }
        records, _ = _collect_records("sheet1", [{"cells": cells, "strings": None}], {})
        self.assertEqual([r.decimal_value for r in records], [Decimal(v) for v in lexemes])
        self.assertEqual([r.entry["text"] for r in records], ["156252.89", "0.016244", "123.4567890123456789", "0"])
        self.assertTrue(records[-1].is_zero)

    def test_extreme_exponents_do_not_become_zero(self):
        for text in ("1e-9999", "1e9999"):
            self.assertEqual(normalize_float_lexeme(text), text)

    def test_control_cannot_point_to_an_unrelated_field(self):
        for index in (-1, False, 1):
            with self.subTest(index=index), self.assertRaises(ValueError):
                score(["first"], {}, [(index, "control", 1, (0, 0, 1, 1))])

    def test_benchmark_cannot_enable_agents_or_raise_the_configured_quota(self):
        cfg = escalation.ToolsConfig.from_file(escalation.DEFAULT_TOOLS_CONFIG)
        assert cfg.agent_bundle is not None
        profile = next(iter(cfg.agent_bundle.profiles.values()))
        with patch.object(escalation.ToolsConfig, "from_file", return_value=cfg):
            facade = escalation.build_agent_facade_for_benchmark(
                profile_id=profile.profile_id, max_calls=profile.max_calls_per_run + 1
            )
        self.assertFalse(facade.config.agent_grant)
        self.assertEqual(facade.config.profiles[profile.profile_id], profile)

    def test_negative_requested_calls_do_not_select_all_but_one_record(self):
        with self.assertRaises(ValueError):
            escalation.build_agent_facade_for_benchmark(max_calls=-1)

    def test_failed_dispatch_counts_without_altering_retry_baseline(self):
        retry = dict(code="a", targets=["missing"], address_correct=0, address_wrong=0, external_calls=0)
        rows = {"retry": [retry]}
        with (
            Scratch() as root,
            patch.object(escalation, "build_agent_facade_for_benchmark"),
            patch.object(escalation, "crop_control_300dpi", return_value=(b"", (1, 1), (0, 0, 1, 1))),
            patch.object(escalation.MediaArtifact, "from_image_bytes") as artifact,
            patch.object(
                escalation, "call_agent_transcribe", return_value=(None, "timeout", 1, {"input_sha256": "a" * 64})
            ),
        ):
            artifact.return_value.artifact_id = "test"
            result = escalation.run_agent_escalation(
                Path(root),
                method_sha="0" * 64,
                mode_rows=rows,
                error_classes={},
                arithmetic={},
                page_statuses=Counter(),
                cascade_local_accepted=0,
                cascade_escalated=1,
                per_doc_stats={},
                escalation_candidates=[(0, "a", Path(root), "0" * 64, 1, 0, "abc", (0, 0, 1, 1), "text", None)],
                controls_map={},
                gold_by_code={"a": ["word"]},
                pdf_docs=[{"code": "a"}],
                max_calls=1,
            )
        self.assertEqual(result["succeeded"], 0)
        self.assertEqual(rows["agy"][0]["external_calls"], 1)
        self.assertEqual(retry["external_calls"], 0)
        self.assertEqual(rows["agy"][0]["targets"], ["missing"])

    def test_drawing_comparison_preserves_element_namespace_declarations(self):
        raw = b'<a xmlns="urn:a"><b xmlns="urn:b"/></a>'
        source = BytesIO()
        with ZipFile(source, "w") as archive:
            for n in range(11):
                archive.writestr(str(n), raw)
        records = (
            (
                f"member{n}",
                dict(
                    member=n,
                    path=path,
                    namespace=namespace,
                    text="",
                    attributes={"xmlns": namespace},
                    range=[0, len(raw)],
                ),
            )
            for n in (5, 10)
            for path, namespace in (("/a[1]/b[1]", "urn:b"), ("/a[1]", "urn:a"))
        )
        self.assertEqual(drawing(source, records), 4)

    def test_product_cannot_reference_the_last_cell_via_negative_index(self):
        cell = dict(
            rows=[1, 2], columns=[0, 1], box=[0, 1, 1, 2], attempts={}, conflict=False, readings={}, alternatives=[]
        )
        page = dict(
            page=1,
            cells=[cell],
            x=[0, 1],
            y=[0, 1, 2],
            column_index_row=0,
            previous=None,
            row_groups=[],
            correction_cw=0,
            independent_cw=0,
            words={"deskew": []},
            unused={},
            anchor="a",
            products=[{"cells": [-1, 0, 0], "status": "exact"}],
        )
        old = dict(page=1, words=0, unassigned=0, cells=0)
        baseline = dict(cells=[], anchor="a", words=[])
        with patch.object(ruled_tables, "verify_points"), self.assertRaises(ValueError):
            ruled_tables.summarize(page, old, baseline)
