"""Neutral unit tests for T22 part 2 OCR, arbitration, borderless density, edge trim, and sparse fallback."""

from __future__ import annotations

import unittest

from PIL import Image

from adapters.ocr.arbitration.config import RetryPolicy
from adapters.ocr.arbitration.reading_arbiter import ReadingArbiter
from adapters.ocr.arbitration.triggers import FormulaCellTrigger, TriggerContext
from adapters.ocr.detection.config import EdgeTrimPolicy, QualityGatePolicy
from adapters.ocr.detection.filters.edge_trim import trim_table_edges
from adapters.ocr.detection.filters.quality_gate import passes_borderless_row_density
from adapters.ocr.service.page_pipeline import _resolve_region_status
from adapters.ocr.service.page_prep import STATUS_NATIVE_ONLY, STATUS_OCR_EMPTY
from adapters.ocr.service.sparse_fallback import (
    SparsePageFallbackPolicy,
    merge_sparse_page_candidates,
)
from adapters.ocr.verification.symbol_probes import (
    NumericConsensusProbe,
    ProbeContext,
    SymbolProbePolicy,
    prefer_numeric_consensus,
)


class T22Part2OcrFixesTests(unittest.TestCase):
    def test_prefer_numeric_consensus_formula_and_fail_closed(self) -> None:
        base_garbled = "(1, 81 25 + 65.3) * 17) | * 0.04"
        v6_clean = "((81,25 + 65,3) / 2 * 7,7) * 2"
        esl_close = "((81,25 + 65,3) /2 * 7,7) * 2"
        v6_stats = {"mean_confidence": 0.96, "min_margin": 0.06}
        esl_stats = {"mean_confidence": 0.93, "min_margin": 0.04}

        cand, meta = prefer_numeric_consensus(base_garbled, esl_close, esl_stats, v6_clean, v6_stats)
        self.assertEqual(cand, v6_clean)
        self.assertIsNotNone(meta)
        self.assertTrue(meta["verified"])
        self.assertEqual(meta["receipt"]["verifier"], "pp_ocrv6_num_consensus")

        # Fail closed when v6 contains non-ASCII/Cyrillic letters.
        cyr_cand, _ = prefer_numeric_consensus("foo", "Итого", esl_stats, "Итого 100", v6_stats)
        self.assertIsNone(cyr_cand)

        # Fail closed on unbalanced parentheses when eslav disagrees slightly.
        unbal_cand, _ = prefer_numeric_consensus(
            "((1 + 2)", "(1 + 2)", esl_stats, "((1 + 2)", {"mean_confidence": 0.97, "min_margin": 0.1}
        )
        self.assertIsNone(unbal_cand)

    def test_numeric_consensus_probe_and_reading_arbiter_receipt(self) -> None:
        img = Image.new("L", (40, 20), 255)
        ctx = ProbeContext(
            clean_crop=img,
            base_text="(41 +46 + 5) * 7,7",
            prep_text="(41 +46 + 5) * 7,7",
            eslav_text="(41 + 46 + 5) * 7,7",
            ctc_stats={"mean_confidence": 0.93, "min_margin": 0.05},
            v6_text="(41 + 46 + 5) * 7,7",
            v6_stats={"mean_confidence": 0.96, "min_margin": 0.07},
        )
        rec = NumericConsensusProbe().probe(ctx, SymbolProbePolicy())
        self.assertIsNotNone(rec)
        self.assertTrue(rec.verified)
        self.assertEqual(rec.after_text, "(41 + 46 + 5) * 7,7")

        arb = ReadingArbiter().arbitrate(
            {
                "readings": {
                    "prepared": {"text": "(41 +46 + 5) * 7,7", "words": [1]},
                    "eslav": {"text": "(41 + 46 + 5) * 7,7", "ctc_stats": ctx.ctc_stats},
                    "pp_ocrv6_num": {"text": "(41 + 46 + 5) * 7,7", "ctc_stats": ctx.v6_stats},
                }
            }
        )
        self.assertEqual(arb.winner, "pp_ocrv6_num")
        self.assertEqual(arb.text, "(41 + 46 + 5) * 7,7")
        self.assertTrue(arb.resolved_conflict)
        self.assertIsNotNone(arb.receipt)
        self.assertTrue(arb.receipt.verified)

    def test_formula_cell_trigger_matches_arithmetic_only(self) -> None:
        trig = FormulaCellTrigger()
        img = Image.new("L", (32, 32), 255)
        pol = RetryPolicy()
        self.assertEqual(trig.evaluate(TriggerContext(img, {}, (0, 0, 32, 32), ("(1 + 2) * 3",)), pol), 0)
        self.assertIsNone(trig.evaluate(TriggerContext(img, {}, (0, 0, 32, 32), ("Итого",)), pol))
        self.assertIsNone(trig.evaluate(TriggerContext(img, {}, (0, 0, 32, 32), ("123,45",)), pol))

    def test_passes_borderless_row_density_rejects_title_page_band(self) -> None:
        xs = [0, 100, 200, 300]
        ys = [0, 20, 40, 60, 80, 100]
        rects = [(r, r + 1, c, c + 1) for r in range(5) for c in range(3)]
        # Title page: 4 rows only in col 0, 1 row across 3 cols -> ratio 0.20 < 0.50.
        title_toks = [
            (0, (10, 5, 80, 15), "Title"),
            (1, (10, 25, 80, 35), "Date"),
            (2, (10, 45, 80, 55), "Sub"),
            (3, (10, 65, 80, 75), "Method"),
            (4, (10, 85, 50, 95), "Sum"),
            (5, (120, 85, 160, 95), "100"),
            (6, (220, 85, 260, 95), "RUB"),
        ]
        self.assertFalse(passes_borderless_row_density(rects, xs, ys, title_toks, QualityGatePolicy()))

        # Real borderless table: all 5 rows span >= 2 columns.
        table_toks = [
            (r * 2 + c, (10 + c * 110, r * 20 + 5, 50 + c * 110, r * 20 + 15), f"v{r}{c}")
            for r in range(5)
            for c in range(2)
        ]
        self.assertTrue(passes_borderless_row_density(rects, xs, ys, table_toks, QualityGatePolicy()))

    def test_trim_table_edges_peels_trailing_signature_rows(self) -> None:
        xs = [0, 40, 80, 120, 160, 200, 240, 280, 320]
        ys = [0, 30, 60, 110, 160]
        h_probs = [[0.99] * 8 for _ in range(5)]
        # Rows 0..1 fully walled; rows 2..3 lack outer walls with weak interior strokes (<=3/9).
        v_probs = [
            [0.99, 0.99, 0.99, 0.99, 0.99, 0.99, 0.99, 0.08, 0.99],
            [0.99, 0.04, 0.99, 0.99, 0.99, 0.99, 0.99, 0.94, 0.99],
            [0.01, 0.55, 0.04, 0.55, 0.80, 0.03, 0.55, 0.55, 0.04],
            [0.00, 0.03, 0.13, 0.92, 0.68, 0.94, 0.14, 0.55, 0.03],
        ]
        _tx, ty, _th, _tv = trim_table_edges(xs, ys, h_probs, v_probs, (), policy=EdgeTrimPolicy())
        self.assertEqual(len(ty) - 1, 2)

    def test_resolve_region_status_pure_vector_vs_raster_scan(self) -> None:
        gaps_vec: list[str] = []
        st_vec = _resolve_region_status({"status": "OCR_EMPTY", "pure_vector_no_text": True}, {}, gaps_vec)
        self.assertEqual(st_vec, STATUS_NATIVE_ONLY)
        self.assertEqual(gaps_vec, [])

        gaps_scan: list[str] = []
        st_scan = _resolve_region_status({"status": "OCR_EMPTY", "pure_vector_no_text": False}, {}, gaps_scan)
        self.assertEqual(st_scan, STATUS_OCR_EMPTY)
        self.assertEqual(gaps_scan, ["ocr_empty"])

    def test_merge_sparse_page_candidates_joins_matching_row_and_filters_overlap(self) -> None:
        existing = [
            {
                "text": "200",
                "quad": [[200.0, 100.0], [260.0, 100.0], [260.0, 130.0], [200.0, 130.0]],
                "confidence": "96.0",
                "pdf_pt": [[0.0, 0.0]] * 4,
                "block": 1,
                "paragraph": 0,
                "line": 0,
            }
        ]
        cands = [
            # Non-overlapping token on same horizontal row -> joins (1, 0, 0) ahead of x=200.
            {
                "text": "2",
                "confidence": 0.99,
                "quad": [[40.0, 102.0], [60.0, 102.0], [60.0, 132.0], [40.0, 132.0]],
                "pdf_pt": [[0.0, 0.0]] * 4,
            },
            # Overlapping token -> skipped.
            {
                "text": "200",
                "confidence": 0.99,
                "quad": [[202.0, 100.0], [262.0, 100.0], [262.0, 130.0], [202.0, 130.0]],
                "pdf_pt": [[0.0, 0.0]] * 4,
            },
            # Low confidence -> skipped.
            {
                "text": "x",
                "confidence": 0.50,
                "quad": [[400.0, 100.0], [420.0, 100.0], [420.0, 130.0], [400.0, 130.0]],
                "pdf_pt": [[0.0, 0.0]] * 4,
            },
        ]
        merged = merge_sparse_page_candidates(existing, cands, policy=SparsePageFallbackPolicy())
        self.assertEqual([w["text"] for w in merged], ["2", "200"])
        self.assertEqual((merged[0]["block"], merged[0]["paragraph"], merged[0]["line"]), (1, 0, 0))

    def test_agy_driver_stages_antigravity_cli_config_in_isolated_home(self) -> None:
        from pathlib import Path

        from adapters.providers.drivers.agy import AgyDriver
        from adapters.providers.models import AgentProfile
        from ops.scratch import Scratch

        with Scratch() as tmp:
            root = Path(tmp)
            fake_home = root / "host_home"
            dest_home = root / "scratch_home"
            dest_home.mkdir()
            for rel in (
                ".gemini/antigravity-cli/settings.json",
                ".gemini/antigravity-cli/jetski_state.pbtxt",
                ".gemini/antigravity-cli/installation_id",
                ".gemini/antigravity-unified-session",
                ".config/antigravity/credential-user-scope",
                ".gemini/unrelated_secret.txt",
            ):
                p = fake_home / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("ok", encoding="utf-8")
            prof = AgentProfile(
                profile_id="agy-test",
                driver="agy",
                kind="cli",
                enabled=True,
                model="Gemini Neon (High)",
                model_family="gemini",
                auth_home=str(fake_home),
            )
            env = AgyDriver()._prepare_env(dest_home, "/usr/bin/agy", prof)
            self.assertEqual(env["HOME"], str(dest_home))
            self.assertTrue((dest_home / ".gemini/antigravity-cli/settings.json").is_file())
            self.assertTrue((dest_home / ".config/antigravity/credential-user-scope").is_file())
            self.assertFalse((dest_home / ".gemini/unrelated_secret.txt").exists())


if __name__ == "__main__":
    unittest.main()
