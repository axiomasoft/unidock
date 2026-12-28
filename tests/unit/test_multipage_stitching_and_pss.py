"""13 edge-case regression suite (`MP-01..MP-13`) for 500-2000p multipage stitching & PSS."""

from __future__ import annotations

import hashlib
import json
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import jsonschema
from PIL import Image, ImageDraw

from adapters.extensions import DomainBlock, DomainDocument
from adapters.ocr.assembly.stitching.column_align import align_columns_vertical
from adapters.ocr.assembly.stitching.horizontal_stitch import stitch_horizontal_pair, stitch_wide_table_pages
from adapters.ocr.detection.grid import continuation
from adapters.ocr.pipeline.dedup import deduplicate_pages, verify_decimal_duplicate
from adapters.ocr.pipeline.document import track_schema_epoch_drift
from adapters.ocr.pipeline.headers import (
    LinWindowTracker,
    MisraGriesCounter,
    analyze_headers_and_epochs,
    is_column_number_progression,
    link_global_modifiers_and_footnotes,
    tokenize_num_slots,
)
from adapters.ocr.pipeline.incremental import (
    AnchorRecord,
    GraphLink,
    IncrementalGraphPipeline,
    InMemoryPageSummaryStore,
    PartGapRecord,
    Pg19BatchSqlBuilder,
)
from adapters.ocr.pipeline.page_order import (
    compute_hodgerank,
    missing_page_probability,
    recover_page_order,
    solve_mwfas_lr_reach_rank,
    solve_open_path_milp,
)
from adapters.ocr.pipeline.pss import (
    BetaCalibrator,
    ClusteredHgCrc,
    PssDualTowerRuntime,
    build_ricot_window,
    segment_page_stream,
)
from adapters.ocr.pipeline.summary import (
    build_page_summary,
    compute_dhash,
    compute_phash,
    hamming_hex,
)
from extensions.estimates import EstimateExtension
from extensions.estimates.engine.stitch_crf import STITCH_STATES
from extensions.estimates.engine.stitcher import stitch_estimate
from extensions.estimates.engine.tablevision_gate import evaluate_tablevision_gate
from extensions.tz import TechnicalSpecExtension
from ops.scratch import Scratch
from tools.audit_stitching_deps import (
    audit_package_licenses,
    audit_wheel_file,
    verify_stitching_manifests,
)

ROOT = Path(__file__).resolve().parents[2]


class _MockHighsVar:
    def __init__(self, name: str) -> None:
        self.name = name

    def __hash__(self) -> int:
        return object.__hash__(self)

    def __mul__(self, other: object) -> _MockHighsExpr:
        return _MockHighsExpr()

    def __rmul__(self, other: object) -> _MockHighsExpr:
        return _MockHighsExpr()

    def __add__(self, other: object) -> _MockHighsExpr:
        return _MockHighsExpr()

    def __radd__(self, other: object) -> _MockHighsExpr:
        return _MockHighsExpr()

    def __sub__(self, other: object) -> _MockHighsExpr:
        return _MockHighsExpr()

    def __le__(self, other: object) -> _MockHighsExpr:
        return _MockHighsExpr()

    def __eq__(self, other: object) -> object:
        return _MockHighsExpr()


class _MockHighsExpr:
    def __add__(self, other: object) -> _MockHighsExpr:
        return self

    def __radd__(self, other: object) -> _MockHighsExpr:
        return self

    def __sub__(self, other: object) -> _MockHighsExpr:
        return self

    def __le__(self, other: object) -> _MockHighsExpr:
        return self

    def __eq__(self, other: object) -> object:
        return self


class _MockHighsModule:
    class Highs:
        def __init__(self) -> None:
            self.vars: list[_MockHighsVar] = []
            self.options: dict[str, object] = {}
            self.constraints = 0

        def setOptionValue(self, k: str, v: object) -> None:
            self.options[k] = v

        def addBinary(self, name: str = "") -> _MockHighsVar:
            v = _MockHighsVar(name)
            self.vars.append(v)
            return v

        def addVariable(self, lb: float = 0.0, ub: float = 1.0, name: str = "") -> _MockHighsVar:
            v = _MockHighsVar(name)
            self.vars.append(v)
            return v

        def addConstr(self, _expr: object) -> None:
            self.constraints += 1

        def maximize(self, _expr: object) -> None:
            pass

        def getModelStatus(self) -> str:
            return "HighsModelStatus.kOptimal"

        def getSolution(self) -> dict[_MockHighsVar, float]:
            # Map scrambled fixture page_nos: 11 (1 of 3) -> 0, 12 (2 of 3) -> 1, 10 (3 of 3) -> 2.
            rank_map = {"u_11": 0.0, "u_12": 1.0, "u_10": 2.0}
            sol: dict[_MockHighsVar, float] = {}
            for v in self.vars:
                if v.name in rank_map:
                    sol[v] = rank_map[v.name]
                elif v.name.startswith("u_"):
                    sol[v] = float(int(v.name.split("_", 1)[1]))
                else:
                    sol[v] = 0.0
            return sol


class MultipageStitchingAndPssSuite(unittest.TestCase):
    def test_mp01_scale_2000_pages_summary_budget_and_linear_ops(self) -> None:
        pages = [
            build_page_summary(
                {
                    "page_no": i,
                    "top_lines": ["Document A-1", f"Page {i} of 2000"],
                    "bottom_lines": ["Footer 2026"],
                    "x_axes": [0.0, 0.1, 0.5, 0.75, 1.0],
                    "rows": [[str(i), f"Item-{i}", f"{i}.50"]],
                    "table_header_rows": [["No", "Desc", "Amt"]],
                    "first_row_index": i,
                    "last_row_index": i,
                }
            )
            for i in range(1, 2001)
        ]
        total_bytes = sum(len(p.serialized_bytes()) for p in pages)
        self.assertLessEqual(total_bytes, 16 * 1024 * 1024, f"total_bytes={total_bytes}")
        dedup = deduplicate_pages(pages, snap="snap2k")
        hdr = analyze_headers_and_epochs(pages, snap="snap2k")
        pss = segment_page_stream(pages, snap="snap2k")
        self.assertEqual(len(dedup.kept_pages), 2000)
        self.assertEqual(len(dedup.excluded_from_summation), 0)
        self.assertIn("document a-<NUM>", hdr.running_headers)
        self.assertEqual(len(pss.segments), 1)
        self.assertEqual(len(pss.segments[0]), 2000)

    def test_mp02_two_stage_dedup_strict_decimal_verifier(self) -> None:
        img = Image.new("RGB", (64, 64), "white")
        draw = ImageDraw.Draw(img)
        draw.rectangle((4, 4, 60, 20), fill="black")
        draw.rectangle((4, 30, 48, 50), fill="gray")
        ph, dh = compute_phash(img), compute_dhash(img)
        self.assertEqual(hamming_hex(ph, ph), 0)
        self.assertEqual(hamming_hex(dh, dh), 0)

        p1 = build_page_summary(
            {
                "page_no": 1,
                "image": img,
                "declared_total": "100,00",
                "code_tokens": ["A-100"],
                "rows": [["1", "Work", "40,00"], ["2", "Part", "60,00"]],
            }
        )
        # Exact SHA-256 + Decimal Jaccard 1.00 duplicate.
        p2 = build_page_summary(
            {
                "page_no": 2,
                "image": img,
                "declared_total": "100.00",
                "code_tokens": ["A-100"],
                "rows": [["1", "Work", "40.00"], ["2", "Part", "60.00"]],
            }
        )
        # Visually identical raster with 1 mutated number -> MUST BE REJECTED.
        p3 = build_page_summary(
            {
                "page_no": 3,
                "image": img,
                "declared_total": "100,00",
                "code_tokens": ["A-100"],
                "rows": [["1", "Work", "40,00"], ["2", "Part", "61,00"]],
            }
        )
        res = deduplicate_pages([p1, p2, p3], snap="s_dup")
        self.assertEqual(res.kept_pages, (1, 2, 3))  # keep policy
        self.assertEqual(res.duplicate_of, {2: 1})
        self.assertEqual(res.excluded_from_summation, frozenset({2}))
        self.assertEqual(len(res.rejected_candidates), 1)
        self.assertEqual(res.rejected_candidates[0].candidate_page, 3)

        # Guarded 0.98 threshold: 99 identical + 1 tiny diff with matching codes & declared_total.
        rows_a = [[str(i), f"R{i}", f"{i + 100}.00"] for i in range(50)]
        rows_b = list(rows_a)
        rows_b[49] = ["49", "R49", "999.00"]
        pa = build_page_summary({"page_no": 10, "rows": rows_a, "code_tokens": ["C-1"], "declared_total": "5000"})
        pb = build_page_summary({"page_no": 11, "rows": rows_b, "code_tokens": ["C-1"], "declared_total": "5000"})
        ok, reason, _ = verify_decimal_duplicate(pa, pb)
        self.assertTrue(ok)
        self.assertEqual(reason, "guarded_decimal_jaccard_0_98")

    def test_mp03_streaming_headers_schema_epoch_and_modifiers(self) -> None:
        self.assertEqual(
            tokenize_num_slots("Report 42 dated 12.05.2026 Vol IV"),
            "report <NUM> dated <DATE> vol <ROMAN>",
        )
        self.assertTrue(is_column_number_progression(["1", "2", "3", "4", "5"]))
        self.assertFalse(is_column_number_progression(["10", "5", "20"]))

        win = LinWindowTracker(window_size=8)
        mg = MisraGriesCounter(k=64)
        for _ in range(4):
            rec = win.observe(["hdr <NUM>"])
            mg.update("hdr <NUM>")
        self.assertIn("hdr <NUM>", rec)
        self.assertIn("hdr <NUM>", mg.frequent(3))

        pages = [
            build_page_summary(
                {
                    "page_no": 1,
                    "top_lines": ["Top 1"],
                    "table_header_rows": [["No", "Name", "Qty", "Sum"]],
                    "table_col_types": ["int", "txt", "dec", "dec"],
                }
            ),
            build_page_summary(
                {
                    "page_no": 2,
                    "top_lines": ["Top 2"],
                    "table_header_rows": [["1", "2", "3", "4"]],
                    "table_col_types": ["int", "txt", "dec", "dec"],
                }
            ),
            build_page_summary(
                {
                    "page_no": 3,
                    "top_lines": ["Top 3"],
                    "table_header_rows": [["Code", "Title", "Unit", "Rate", "Base", "Curr"]],
                    "table_col_types": ["txt", "txt", "txt", "dec", "dec", "dec"],
                }
            ),
        ]
        hr = analyze_headers_and_epochs(pages, snap="s_hdr")
        self.assertEqual(hr.page_epochs[1], 0)
        self.assertEqual(hr.page_epochs[2], 0)
        self.assertEqual(hr.page_epochs[3], 1)
        self.assertEqual({lk.relation for lk in hr.links}, {"repeats_header_of", "schema_mutation_at"})

        raw_pages = [
            {"page_no": 1, "anchor_ref": "p1-h", "text": "row * value"},
            {"page_no": 2, "anchor_ref": "p2-h", "text": "* global note\nscale: x1000"},
        ]
        mod_res = link_global_modifiers_and_footnotes(
            raw_pages, snap="s_hdr", modifier_matchers=(("scale_1000", lambda ln: "x1000" in ln),)
        )
        self.assertEqual({lk.relation for lk in mod_res.links}, {"modifies_scope", "footnote_ref_of"})
        self.assertEqual(raw_pages[0]["text"], "row * value")  # raw cell untouched

        drift = track_schema_epoch_drift(
            [
                ["1", "A", "10,00"],
                ["2", "B", "20,00"],
                ["3", "C", "30,00"],
                ["X", "Y", "Z", "40,00", "50,00"],
            ],
            baseline_rows=3,
        )
        self.assertGreaterEqual(drift.schema_epoch, 1)
        self.assertGreater(drift.features.hamming_max, 0.45)

    def test_mp04_hodgerank_mwfas_open_path_milp_and_order_conflict(self) -> None:
        # Scrambled pages [3, 1, 2] -> recovered [1, 2, 3] via mock HiGHS Open-Path MILP.
        scrambled = [
            build_page_summary(
                {"page_no": 10, "top_lines": ["H", "3 of 3"], "brought_forward": "200", "x_axes": [0, 0.3, 1]}
            ),
            build_page_summary(
                {"page_no": 11, "top_lines": ["H", "1 of 3"], "carry_forward": "100", "x_axes": [0, 0.3, 1]}
            ),
            build_page_summary(
                {
                    "page_no": 12,
                    "top_lines": ["H", "2 of 3"],
                    "brought_forward": "100",
                    "carry_forward": "200",
                    "x_axes": [0, 0.3, 1],
                }
            ),
        ]
        ord_res = recover_page_order(scrambled, snap="s_ord", highspy_module=_MockHighsModule())
        self.assertEqual(ord_res.solver_backend, "highs_open_path_milp")
        self.assertEqual([p.page_no for p in ord_res.ordered_pages], [11, 12, 10])
        self.assertLessEqual(ord_res.hodgerank_kappa_max, 0.25)

        # Direct cycle 1->2->3->1 with equal strong weight yields kappa_cyc > 0.25 -> order_conflict_gap.
        cyc_edges = {(1, 2): 5.0, (2, 3): 5.0, (3, 1): 5.0}
        hr = compute_hodgerank([1, 2, 3], cyc_edges, kappa_threshold=0.25)
        self.assertTrue(hr.order_conflict)
        self.assertGreater(hr.kappa_cyc, 0.25)
        mw_order, removed = solve_mwfas_lr_reach_rank([1, 2, 3], cyc_edges)
        self.assertEqual(len(mw_order), 3)
        self.assertEqual(len(removed), 1)
        with patch.dict("sys.modules", {"highspy": None}):
            dp_order, dp_backend = solve_open_path_milp([1, 2, 3], {(2, 1): 5.0, (1, 3): 5.0})
        self.assertEqual(dp_order, [2, 1, 3])
        self.assertEqual(dp_backend, "exact_dp_fallback")

    def test_mp05_missing_page_gap_barrier_forbids_all_stitching(self) -> None:
        p1 = build_page_summary(
            {
                "page_no": 1,
                "top_lines": ["H", "1 of 5"],
                "carry_forward": "100",
                "last_row_index": 5,
                "x_axes": [0, 0.2, 1],
            }
        )
        p3 = build_page_summary(
            {
                "page_no": 2,
                "top_lines": ["H", "3 of 5"],
                "brought_forward": "350",
                "first_row_index": 15,
                "x_axes": [0, 0.2, 1],
            }
        )
        prob, feats = missing_page_probability(p1, p3)
        self.assertGreaterEqual(prob, 0.50)
        self.assertEqual(feats["page_num_jump"], 1.0)
        ord_res = recover_page_order([p1, p3], snap="s_gap")
        self.assertEqual(len(ord_res.missing_gaps), 1)
        mg = ord_res.missing_gaps[0]
        self.assertEqual(mg.part_gap.state, "gap")
        self.assertEqual(mg.part_gap.reason, "missing_page_gap")
        self.assertEqual(mg.part_gap.blocks, 0)
        self.assertEqual(mg.link.relation, "missing_gap_before")

        # 0 stitches across missing_page_gap in vertical, horizontal, PSS, and estimate stitcher.
        v_res = align_columns_vertical([0, 0.2, 0.5, 1], [0, 0.2, 0.5, 1], blocked_by_gap=True)
        self.assertFalse(v_res.is_continuation)
        self.assertEqual(v_res.status, "blocked_by_missing_page_gap")

        h_res = stitch_horizontal_pair(
            {"y_axes": [0, 0.5, 1], "rows": []},
            {"y_axes": [0, 0.5, 1], "rows": []},
            blocked_by_gap=True,
        )
        self.assertFalse(h_res.stitched)
        self.assertEqual(h_res.status, "blocked_by_missing_page_gap")

        pss_res = segment_page_stream([p1, p3], snap="s_gap", hard_barriers=ord_res.hard_barriers)
        self.assertEqual(pss_res.segments, ((1,), (2,)))

        est = {
            "rows": [
                {"row_index": 0, "row_type": "item", "page": 1, "name": "Split precursor"},
                {"row_index": 1, "row_type": "item", "page": 2, "name": "", "total_price_curr": "50.00"},
            ],
            "items": [],
            "gaps": [],
        }
        rep = stitch_estimate(est, missing_page_gaps=list(ord_res.hard_barriers))
        self.assertEqual(rep["merged_split_rows"], [])
        self.assertEqual(len(rep["unmatched_incomplete"]), 1)
        self.assertEqual(rep["tablevision_gate"]["status"], "WITHHELD")

    def test_mp06_three_tier_pss_precision_cold_start_and_ricot(self) -> None:
        rt = PssDualTowerRuntime()
        self.assertIn(rt.create_session().status, ("ORT_UNAVAILABLE", "WEIGHTS_UNAVAILABLE"))

        # Cold start (< 30 families) widens thresholds conservatively.
        crc = ClusteredHgCrc(n_min_families=30, alpha=0.005)
        small_cal = [(f"fam_{i}", 0.9 if i % 2 else 0.1, i % 2) for i in range(10)]
        th_cold = crc.calibrate(small_cal)
        self.assertTrue(th_cold.cold_start)

        # >= 30 families calibrates false-merge-safe thresholds.
        full_cal = [(f"fam_{i}", 0.92 if j else 0.08, j) for i in range(40) for j in (0, 1)]
        th_warm = crc.calibrate(full_cal)
        self.assertFalse(th_warm.cold_start)
        cal = BetaCalibrator.fit([0.1, 0.2, 0.8, 0.9], [0, 0, 1, 1])

        # Build 250 boundaries (125 true new-doc via outline/title/reset, 125 continuations).
        stream = []
        for doc_i in range(125):
            stream.append(
                build_page_summary(
                    {
                        "page_no": doc_i * 2 + 1,
                        "outline_titles": [f"Doc-{doc_i}"],
                        "has_title_block": True,
                        "page_number_label": [1, 2],
                        "top_lines": [f"Hdr-{doc_i}"],
                        "table_col_types": ["int", "txt", "dec"],
                        "carry_forward": "100",
                    }
                )
            )
            stream.append(
                build_page_summary(
                    {
                        "page_no": doc_i * 2 + 2,
                        "outline_titles": [f"Doc-{doc_i}"],
                        "page_number_label": [2, 2],
                        "top_lines": [f"Hdr-{doc_i}"],
                        "table_col_types": ["int", "txt", "dec"],
                        "brought_forward": "100",
                    }
                )
            )
        pss_res = segment_page_stream(stream, snap="s_pss", calibrator=cal, hg_crc=crc)
        self.assertEqual(len(pss_res.segments), 125)
        false_merges = sum(1 for seg in pss_res.segments if len(seg) > 2)
        self.assertEqual(false_merges, 0)

        # Gray-zone page pair: cpu-only -> boundary_ambiguous_gap; gpu-hybrid -> RICoT w_max <= 6.
        g_left = build_page_summary({"page_no": 1, "top_lines": ["Alpha"], "table_col_types": ["txt", "dec"]})
        g_right = build_page_summary({"page_no": 2, "top_lines": ["AlphaX"], "table_col_types": ["txt", "dec"]})
        amb_dt = PssDualTowerRuntime(scorer=lambda a, b: 0.5)
        cpu_res = segment_page_stream([g_left, g_right], snap="s_g", profile="cpu-only", dual_tower=amb_dt)
        self.assertEqual(cpu_res.decisions[0].decision, "BOUNDARY_GAP")
        self.assertEqual(cpu_res.gaps[0].reason, "boundary_ambiguous_gap")

        win = build_ricot_window([g_left, g_right], 0, w_max=6)
        self.assertLessEqual(len(win), 6)
        with self.assertRaises(ValueError):
            build_ricot_window([g_left, g_right], 0, w_max=7)
        gpu_res = segment_page_stream(
            [g_left, g_right],
            snap="s_g",
            profile="gpu-hybrid",
            dual_tower=amb_dt,
            ricot_resolver=lambda _w, _i: "NEW_DOC",
        )
        self.assertEqual(gpu_res.decisions[0].decision, "NEW_DOC")
        self.assertEqual(gpu_res.decisions[0].tier, 3)

    def test_mp07_vertical_alignment_f1_ge_095_and_low_false_merges(self) -> None:
        base = [0.0, 0.08, 0.35, 0.50, 0.65, 0.82, 1.0]
        tp = fp = fn = tn = 0
        # 120 positive continuation pairs (zoom, shift, 2:1 merge, 1:2 split).
        for k in range(120):
            s = 0.88 + (k % 25) * 0.012  # [0.88 .. 1.168]
            t = -0.08 + (k % 17) * 0.01
            scaled = [s * x + t for x in base]
            if k % 5 == 0:
                scaled = scaled[:2] + scaled[3:]  # 2:1_MERGE (missing internal border)
            elif k % 7 == 0:
                mid = (scaled[2] + scaled[3]) * 0.5
                scaled = scaled[:3] + [mid] + scaled[3:]  # 1:2_SPLIT
            res = align_columns_vertical(base, scaled)
            if res.is_continuation:
                tp += 1
            else:
                fn += 1

        # 100 negative distinct-table pairs.
        for k in range(100):
            other = (
                [0.0, 0.25 + (k % 5) * 0.03, 0.58, 0.91, 1.0]
                if k % 2 == 0
                else [0.0, 0.14, 0.27, 0.39, 0.52, 0.63, 0.74, 0.88, 1.0]
            )
            res = align_columns_vertical(base, other)
            if res.is_continuation:
                fp += 1
            else:
                tn += 1

        prec = tp / max(1, tp + fp)
        rec = tp / max(1, tp + fn)
        f1 = (2 * prec * rec) / max(1e-9, prec + rec)
        self.assertGreaterEqual(f1, 0.95, f"f1={f1:.4f} tp={tp} fp={fp} fn={fn}")
        self.assertLess(fp / 100.0, 0.01, f"fp={fp}")

        # Legacy facade delegates to new MSAC aligner.
        self.assertTrue(continuation(base, [1.05 * x + 0.02 for x in base]))
        # Low inliers -> GAP_LOW_INLIERS
        low_in = align_columns_vertical([0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 1.0], [0.0, 0.18, 0.37, 0.61, 0.79, 0.93, 1.0])
        self.assertEqual(low_in.status, "GAP_LOW_INLIERS")

    def test_mp08_horizontal_15_25_cols_precision_ge_098(self) -> None:
        def make_pair(n_left: int, n_right: int, rep: int, scale: float, *, bad_y: bool = False):
            a1 = {"v": 1, "part": "p1", "ref": f"l-{n_left}"}
            a2 = {"v": 1, "part": "p2", "ref": f"r-{n_right}"}
            ly = [0.0, 0.15, 0.30, 0.55, 0.75, 1.0]
            ry = [0.0, 0.42, 0.46, 0.91, 0.95, 1.0] if bad_y else [scale * y for y in ly]
            lp = {
                "page_no": 1,
                "band_id": 0,
                "anchor_ref": "p1-h",
                "y_axes": ly,
                "header_numbers": [str(i) for i in range(1, n_left + 1)],
                "rows": [
                    {
                        "address": a1,
                        "cells": [{"text": f"ID-{r}" if c == 0 else f"L{r}C{c}", "address": a1} for c in range(n_left)],
                    }
                    for r in range(5)
                ],
            }
            r_hdr = [str(i) for i in range(1, rep + 1)] + [str(i) for i in range(n_left + 1, n_left + n_right + 1)]
            rp = {
                "page_no": 2,
                "band_id": 0,
                "anchor_ref": "p2-h",
                "y_axes": ry,
                "header_numbers": r_hdr,
                "rows": [
                    {
                        "address": a2,
                        "cells": [
                            {"text": f"ID-{r}" if c == 0 else f"R{r}C{c}", "address": a2} for c in range(rep + n_right)
                        ],
                    }
                    for r in range(5)
                ],
            }
            return lp, rp, a1, a2

        tp = fp = 0
        for cols_total in range(15, 26):
            lp, rp, a1, a2 = make_pair(10, cols_total - 10, 1, 1.04)
            res = stitch_horizontal_pair(lp, rp, snap="s_h")
            if res.stitched:
                tp += 1
                self.assertEqual(res.merged_col_count, cols_total)
                self.assertEqual(res.deduped_left_cols, (0,))
                self.assertEqual(res.merged_rows[0]["source_addresses"], [a1, a2])
                self.assertEqual(res.merged_rows[0]["cells"][0]["source_addresses"], [a1, a2])

        # Negative cases with mismatched Y geometry -> horizontal_align_gap.
        for _ in range(10):
            lp, rp, _, _ = make_pair(10, 8, 1, 1.0, bad_y=True)
            res = stitch_horizontal_pair(lp, rp, snap="s_h")
            if res.stitched:
                fp += 1
            else:
                self.assertEqual(res.status, "horizontal_align_gap")

        self.assertGreaterEqual(tp / max(1, tp + fp), 0.98)

        # Both overThenDown and downThenOver wide modes succeed.
        lp, rp, _, _ = make_pair(10, 6, 1, 1.0)
        otd = stitch_wide_table_pages([lp, rp], layout_order="overThenDown", snap="s_h")
        self.assertEqual(otd["bands"][0]["cols"], 16)
        dto = stitch_wide_table_pages([lp, rp], layout_order="downThenOver", snap="s_h")
        self.assertEqual(dto["bands"][0]["cols"], 16)

    def test_mp09_salsa_early_cutoff_and_pg19_link_contracts(self) -> None:
        store = InMemoryPageSummaryStore()
        pipe = IncrementalGraphPipeline(store)
        m = hashlib.sha256(b"test-method").hexdigest()

        def mk_link(a, b):
            return [
                GraphLink(
                    src="sn1",
                    a=a.anchor_ref,
                    dst="sn1",
                    b=b.anchor_ref,
                    relation="continuation_of",
                    method=m,
                    certainty=0.95,
                )
            ]

        rev1 = [
            build_page_summary(
                {
                    "page_no": 1,
                    "top_lines": ["Header A"],
                    "bottom_lines": ["Footer 1"],
                    "text": "Header A\nCell 100\nFooter 1",
                    "rows": [["1", "A", "100"], ["2", "Mid", "100"], ["3", "End", "50"]],
                    "x_axes": [0, 0.2, 1],
                }
            ),
            build_page_summary(
                {
                    "page_no": 2,
                    "top_lines": ["Header A"],
                    "bottom_lines": ["Footer 2"],
                    "text": "Header A\nCell 200\nFooter 2",
                    "rows": [["4", "B", "200"], ["5", "End", "60"]],
                    "x_axes": [0, 0.2, 1],
                }
            ),
        ]
        u1 = pipe.sync_and_link("sn1", rev1, epoch=1, link_pair_fn=mk_link)
        self.assertEqual(len(u1.recomputed_links), 1)
        self.assertEqual(u1.early_cutoff_pages, ())

        # Rev 2 changes internal middle cell value ONLY -> summary_sha unchanged -> 0 recomputed lib_link!
        rev2 = [
            build_page_summary(
                {
                    "page_no": 1,
                    "top_lines": ["Header A"],
                    "bottom_lines": ["Footer 1"],
                    "text": "Header A\nCell 101\nFooter 1",
                    "rows": [["1", "A", "100"], ["2", "Mid", "101"], ["3", "End", "50"]],
                    "x_axes": [0, 0.2, 1],
                }
            ),
            rev1[1],
        ]
        u2 = pipe.sync_and_link("sn1", rev2, epoch=2, link_pair_fn=mk_link)
        self.assertEqual(len(u2.recomputed_links), 0)
        self.assertIn(1, u2.early_cutoff_pages)
        self.assertEqual(
            set(u2.reused_links[0].to_fs_link_row()), {"src", "a", "dst", "b", "relation", "method", "certainty"}
        )

        # Missing anchor fails closed.
        with self.assertRaisesRegex(ValueError, "missing_lib_anchor"):
            store.commit_links([GraphLink("sn1", "no-such-a", "sn1", "no-such-b", "duplicate_of", m, 1.0)])

        # Gap constraint + PG 19 SQL templates + cycle-safe traversal.
        store.record_part_gap(PartGapRecord("sn1", "gap-1", 9, {"kind": "gap"}, "acl", "missing_page_gap", m))
        store.register_anchors([AnchorRecord("sn1", "c1", "p1", 0, {}), AnchorRecord("sn1", "c2", "p2", 0, {})])
        store.commit_links(
            [
                GraphLink("sn1", "c1", "sn1", "c2", "continuation_of", m, 0.9),
                GraphLink("sn1", "c2", "sn1", "c1", "continuation_of", m, 0.9),
            ]
        )
        walk = store.traverse_links_cycle_safe("sn1", "c1", "continuation_of", max_depth=2048)
        self.assertTrue(any(ref == "c1" and cyc for ref, _, cyc in walk))
        self.assertIn("ON CONFLICT (summary_sha) DO SELECT", Pg19BatchSqlBuilder.UPSERT_SUMMARY_BLOB)
        self.assertIn("WITH RECURSIVE", Pg19BatchSqlBuilder.TRAVERSE_LINKS_CYCLE)

    def test_mp10_estimate_18_state_crf_fsm_cf_bf_and_resources(self) -> None:
        self.assertEqual(len(STITCH_STATES), 18)
        weights = json.loads((ROOT / "extensions/estimates/model.json").read_text(encoding="utf-8"))["weights"]
        a1 = {"v": 1, "part": "p1", "ref": "r1"}
        a2 = {"v": 1, "part": "p2", "ref": "r2"}
        est = {
            "sections": [{"section_id": "sec_1", "position": 1, "title": "S1", "declared_subtotal": "100.00"}],
            "rows": [
                {"row_index": 0, "row_type": "section_header", "section_id": "sec_1", "page": 1, "name": "S1"},
                {
                    "row_index": 1,
                    "row_type": "item",
                    "section_id": "sec_1",
                    "page": 1,
                    "code": "C1",
                    "name": "Main work",
                    "total_price_curr": "100.00",
                    "address": a1,
                },
                {
                    "row_index": 2,
                    "row_type": "item",
                    "section_id": "sec_1",
                    "page": 1,
                    "name": "Итого по странице",
                    "total_price_curr": "100.00",
                },
                {
                    "row_index": 3,
                    "row_type": "item",
                    "section_id": "sec_1",
                    "page": 2,
                    "name": "Перенесено с предыдущей страницы",
                    "total_price_curr": "100.00",
                },
                {
                    "row_index": 4,
                    "row_type": "item",
                    "section_id": "sec_1",
                    "page": 2,
                    "name": "ОЗП рабочих",
                    "total_price_curr": "20.00",
                    "address": a2,
                },
                {
                    "row_index": 5,
                    "row_type": "item",
                    "section_id": "sec_1",
                    "page": 2,
                    "name": "ЭМ машины",
                    "total_price_curr": "15.00",
                    "address": a2,
                },
                {
                    "row_index": 6,
                    "row_type": "item",
                    "section_id": "sec_1",
                    "page": 2,
                    "name": "В т.ч. ЗПМ",
                    "total_price_curr": "5.00",
                    "address": a2,
                },
                {
                    "row_index": 7,
                    "row_type": "item",
                    "section_id": "sec_1",
                    "page": 2,
                    "name": "Мат ресурс",
                    "total_price_curr": "30.00",
                    "address": a2,
                },
                {
                    "row_index": 8,
                    "row_type": "item",
                    "section_id": "sec_1",
                    "page": 2,
                    "name": "Коэффициент стесненности",
                    "total_price_curr": "1.15",
                    "address": a2,
                },
            ],
            "items": [],
            "totals": [{"node_id": "t1", "position": 1, "label": "Итого", "kind": "grand_total", "amount": "100.00"}],
            "gaps": [],
        }
        rep = stitch_estimate(est, weights=weights)
        self.assertEqual(len(est["items"]), 1)
        self.assertEqual(len(est["items"][0]["resources"]), 5)
        self.assertEqual(len(rep["cf_bf_rows"]), 2)
        self.assertEqual(est["items"][0]["source_addresses"], [a1, a2])
        self.assertEqual(rep["tablevision_gate"]["status"], "EXACT")

    def test_mp11_tablevision_gate_four_statuses_and_omit1_dup1(self) -> None:
        # EXACT
        ok_est = {
            "items": [{"row_index": 0, "total_price_curr": "10.00"}, {"row_index": 1, "total_price_curr": "20.00"}],
            "sections": [],
            "totals": [{"kind": "grand_total", "amount": "30.00"}],
        }
        self.assertEqual(evaluate_tablevision_gate(ok_est)["status"], "EXACT")

        # SOURCE_DISCREPANCY + Omit1
        omit_est = {
            "items": [{"row_index": 0, "total_price_curr": "10.00"}],
            "sections": [],
            "totals": [{"kind": "grand_total", "amount": "35.00"}],
        }
        g_omit = evaluate_tablevision_gate(
            omit_est,
            excluded_candidates=[
                {"row_index": 9, "page": 2, "total_price_curr": "25.00", "reason": "orphan_numbers_unmatched"}
            ],
        )
        self.assertEqual(g_omit["status"], "SOURCE_DISCREPANCY")
        self.assertEqual(g_omit["diagnostics"][0]["diagnosis"], "Omit1")
        self.assertEqual(omit_est["items"][0]["total_price_curr"], "10.00")  # zero silent edit

        # SOURCE_DISCREPANCY + Dup1
        dup_est = {
            "items": [
                {"row_index": 0, "total_price_curr": "10.00"},
                {"row_index": 1, "total_price_curr": "20.00"},
                {"row_index": 2, "total_price_curr": "20.00"},
            ],
            "sections": [],
            "totals": [{"kind": "grand_total", "amount": "30.00"}],
        }
        g_dup = evaluate_tablevision_gate(dup_est)
        self.assertEqual(g_dup["status"], "SOURCE_DISCREPANCY")
        self.assertEqual(g_dup["diagnostics"][0]["diagnosis"], "Dup1")

        # WITHHELD (CF != BF)
        g_cf = evaluate_tablevision_gate(
            ok_est,
            cf_bf_pairs=[{"left_page": 1, "right_page": 2, "carry_forward": "10.00", "brought_forward": "12.00"}],
        )
        self.assertEqual(g_cf["status"], "WITHHELD")

        # UNVERIFIED (no declared totals)
        unv_est = {"items": [{"row_index": 0, "total_price_curr": "10.00"}], "sections": [], "totals": []}
        self.assertEqual(evaluate_tablevision_gate(unv_est)["status"], "UNVERIFIED")

    def test_mp12_supply_chain_sha256_pth_and_agpl_audit(self) -> None:
        verified = verify_stitching_manifests()
        self.assertEqual(len(verified), 3)
        pkg_doc = json.loads((ROOT / "engines/stitching/packages.json").read_text(encoding="utf-8"))
        self.assertEqual(audit_package_licenses(pkg_doc), [])
        self.assertTrue(
            audit_package_licenses(
                {"packages": {"evil": {"license": "AGPL-3.0-only", "pth_allowed": False, "in_git": False}}}
            )
        )

        with Scratch() as folder:
            w_ok = Path(folder) / "clean-1.0.0-py3-none-any.whl"
            with zipfile.ZipFile(w_ok, "w") as zf:
                zf.writestr("clean-1.0.0.dist-info/METADATA", "Name: clean\nVersion: 1.0.0\nLicense: MIT\n")
            sha_ok = hashlib.sha256(w_ok.read_bytes()).hexdigest()
            self.assertTrue(audit_wheel_file(w_ok, expected_sha256=sha_ok).passed)
            self.assertFalse(audit_wheel_file(w_ok, expected_sha256="0" * 64).passed)

            w_pth = Path(folder) / "pth-1.0.0-py3-none-any.whl"
            with zipfile.ZipFile(w_pth, "w") as zf:
                zf.writestr("pth-1.0.0.dist-info/METADATA", "Name: pth\nVersion: 1.0.0\nLicense: MIT\n")
                zf.writestr("malicious.pth", "import os\n")
            sha_pth = hashlib.sha256(w_pth.read_bytes()).hexdigest()
            res_pth = audit_wheel_file(w_pth, expected_sha256=sha_pth)
            self.assertFalse(res_pth.passed)
            self.assertTrue(any("forbidden_pth_entries" in e for e in res_pth.errors))

            w_agpl = Path(folder) / "copyleft-1.0.0-py3-none-any.whl"
            with zipfile.ZipFile(w_agpl, "w") as zf:
                zf.writestr(
                    "copyleft-1.0.0.dist-info/METADATA", "Name: copyleft\nVersion: 1.0.0\nLicense: AGPL-3.0-or-later\n"
                )
            sha_agpl = hashlib.sha256(w_agpl.read_bytes()).hexdigest()
            res_agpl = audit_wheel_file(w_agpl, expected_sha256=sha_agpl)
            self.assertFalse(res_agpl.passed)
            self.assertTrue(any("forbidden_license" in e for e in res_agpl.errors))

    def test_mp13_extensions_estimates_and_tz_schema_parity(self) -> None:
        est_schema = json.loads((ROOT / "extensions/estimates/schema.json").read_text(encoding="utf-8"))
        tz_schema = json.loads((ROOT / "extensions/tz/schema.json").read_text(encoding="utf-8"))
        est_val = jsonschema.Draft202012Validator(est_schema)
        tz_val = jsonschema.Draft202012Validator(tz_schema)

        est_doc = DomainDocument(
            doc_id="mp13_est",
            family_id="fam_mp13",
            cohort="train",
            blocks=(
                DomainBlock("t0", page=1, role="title", text="Локальная смета № 13"),
                DomainBlock(
                    "tbl",
                    page=1,
                    role="table",
                    text="",
                    address={
                        "v": 1,
                        "space": "s",
                        "rev": "r",
                        "snap": "sn",
                        "part": "p1",
                        "ref": "r1",
                        "selector": {"kind": "record", "path": ["1"]},
                    },
                    table={
                        "rows": 2,
                        "cols": 5,
                        "cells": [
                            {"row": 0, "col": 0, "text": "№"},
                            {"row": 0, "col": 1, "text": "Наименование"},
                            {"row": 0, "col": 2, "text": "Кол-во"},
                            {"row": 0, "col": 3, "text": "Цена"},
                            {"row": 0, "col": 4, "text": "Стоимость"},
                            {"row": 1, "col": 0, "text": "1"},
                            {"row": 1, "col": 1, "text": "Позиция"},
                            {"row": 1, "col": 2, "text": "2"},
                            {"row": 1, "col": 3, "text": "50,00"},
                            {"row": 1, "col": 4, "text": "100,00"},
                        ],
                    },
                ),
            ),
        )
        est_res = EstimateExtension().analyze(est_doc)
        est_val.validate(est_res.entities[0])
        self.assertIn("tablevision_gate", est_res.entities[0]["stitch_report"])

        tz_doc = DomainDocument(
            doc_id="mp13_tz",
            family_id="fam_mp13",
            cohort="train",
            blocks=(
                DomainBlock("t1", page=1, role="title", text="Техническое задание"),
                DomainBlock(
                    "p1", page=1, role="paragraph", text="Обязательное требование к оборудованию: напряжение 220 В."
                ),
            ),
        )
        tz_res = TechnicalSpecExtension().analyze(tz_doc)
        for ent in tz_res.entities:
            tz_val.validate(ent)


if __name__ == "__main__":
    unittest.main()
