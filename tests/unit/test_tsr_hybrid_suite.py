"""Regression and acceptance suite TSR-01..TSR-10 for `tsr-grid/1`."""

from __future__ import annotations

import hashlib
import json
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator
from PIL import Image, ImageDraw

from adapters.ocr.detection import ruled
from adapters.ocr.detection.borderless import detect_borderless_grid
from adapters.ocr.detection.channels.cv_lines import extract_cv_lines, normalize_channel_a_segments
from adapters.ocr.detection.ink_assign import Token, assign_tokens_ink_aware, glue_unary_signs
from adapters.ocr.detection.milp.milp_tiling import fuse_axes, solve_rectangular_tiling
from adapters.ocr.detection.tsr_tatr import (
    ArchetypeConfig,
    TsrOnnxRuntime,
    classify_archetype,
    plan_row_strips,
    run_tatr_striped,
    split_merged_tables,
    verify_tsr_manifests,
)
from adapters.ocr.verification.grid_verifier import (
    build_cell_address,
    compute_grits_top,
    validate_tsr_grid_schema,
    verify_tsr_grid,
)
from ops.scratch import Scratch
from tools.learning.tsr_edge_trainer import EDGE_FEATURE_NAMES, train_edge_classifier, train_tsr_weights_in_bwrap

ROOT = Path(__file__).resolve().parents[2]
ADDRESS_SCHEMA = Draft202012Validator(json.loads((ROOT / "schemas/v1/address.json").read_text(encoding="utf-8")))


class _MockExpr:
    def __init__(self, key: str = "expr") -> None:
        self.key = key

    def __mul__(self, _other):
        return self

    def __rmul__(self, _other):
        return self

    def __add__(self, _other):
        return self

    def __radd__(self, _other):
        return self

    def __sub__(self, _other):
        return self

    def __le__(self, _other):
        return ("le", self.key)

    def __ge__(self, _other):
        return ("ge", self.key)


class _MockHighs:
    def __init__(self, *, timeout: bool = False) -> None:
        self.timeout = timeout
        self.options: dict[str, object] = {}
        self.constrs: list[object] = []
        self.vars: list[str] = []

    def setOptionValue(self, k: str, v: object) -> None:
        self.options[k] = v

    def addBinary(self, name: str = "") -> _MockExpr:
        self.vars.append(name)
        return _MockExpr(name)

    def addVariable(self, lb: float = 0.0, ub: float = 1.0, name: str = "") -> _MockExpr:
        del lb, ub
        self.vars.append(name)
        return _MockExpr(name)

    def addConstr(self, expr: object) -> None:
        self.constrs.append(expr)

    def maximize(self, _obj: object) -> None:
        pass

    def getModelStatus(self) -> str:
        return "TimeLimitReached" if self.timeout else "Optimal"

    def getSolution(self) -> dict[object, float]:
        return {}


class _MockHighsModule:
    def __init__(self, *, timeout: bool = False) -> None:
        self.last: _MockHighs | None = None
        self.timeout = timeout

    def Highs(self) -> _MockHighs:
        self.last = _MockHighs(timeout=self.timeout)
        return self.last


def _draw_table_image(
    x_axes: list[int],
    y_axes: list[int],
    *,
    dashed_rows: set[int] = frozenset(),
    broken_v: set[tuple[int, int]] = frozenset(),
    stamp_box: tuple[int, int, int, int] | None = None,
) -> Image.Image:
    im = Image.new("RGB", (x_axes[-1] + 40, y_axes[-1] + 40), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    if stamp_box is not None:
        draw.ellipse(stamp_box, fill=(65, 105, 225))
    for r, y in enumerate(y_axes):
        if r in dashed_rows:
            for x in range(x_axes[0], x_axes[-1], 16):
                draw.line((x, y, min(x + 9, x_axes[-1]), y), fill=(20, 20, 20), width=2)
        else:
            draw.line((x_axes[0], y, x_axes[-1], y), fill=(20, 20, 20), width=2)
    for c, x in enumerate(x_axes):
        for r, (y0, y1) in enumerate(zip(y_axes, y_axes[1:], strict=False)):
            if (r, c) in broken_v:
                mid = (y0 + y1) // 2
                draw.line((x, y0, x, max(y0, mid - 6)), fill=(20, 20, 20), width=2)
                draw.line((x, min(y1, mid + 6), x, y1), fill=(20, 20, 20), width=2)
            else:
                draw.line((x, y0, x, y1), fill=(20, 20, 20), width=2)
    return im


class HybridTsrSuiteTests(unittest.TestCase):
    def test_tsr_01_channel_a_vector_grid_and_cad_overflow(self) -> None:
        xs_pt = [40, 140, 240, 340, 440]
        ys_pt = [100, 130, 160, 190]
        segs = []
        for y in ys_pt:
            # Split with 1.8 pt gap to verify join <= 2.5 pt and 0.6 pt drift to verify snap <= 1.5 pt.
            segs.append(
                {
                    "o": "H",
                    "x0": xs_pt[0] * 1000,
                    "y0": y * 1000,
                    "x1": 240_000,
                    "y1": y * 1000,
                    "t": 1000,
                    "k": "stroke",
                    "d": False,
                    "z": 1,
                }
            )
            segs.append(
                {
                    "o": "H",
                    "x0": 241_800,
                    "y0": (y * 1000) + 600,
                    "x1": xs_pt[-1] * 1000,
                    "y1": (y * 1000) + 600,
                    "t": 1500,
                    "k": "fill",
                    "d": False,
                    "z": 2,
                }
            )
        for x in xs_pt:
            segs.append(
                {
                    "o": "V",
                    "x0": x * 1000,
                    "y0": ys_pt[0] * 1000,
                    "x1": x * 1000,
                    "y1": ys_pt[-1] * 1000,
                    "t": 1000,
                    "k": "stroke",
                    "d": False,
                    "z": 3,
                }
            )
        ops = {"channel_a_status": "ok", "channel_a_segments": segs}
        ch_a = normalize_channel_a_segments(ops, dpi=144)
        self.assertEqual(ch_a.status, "ok")
        self.assertEqual(len(ch_a.x_axes_px), 5)
        self.assertEqual(len(ch_a.y_axes_px), 4)
        self.assertTrue(all(abs(s.prob - 0.98) < 1e-9 for s in ch_a.segments))

        doc, _ = ruled.recognize_table_grid(operators=ops, dpi=144, page_size_px=(1000, 600))
        self.assertEqual(doc["channels"]["vector"]["status"], "ok")
        self.assertTrue(doc["invariants"]["passed"])
        pred_rects = [(c["rows"][0], c["rows"][1], c["columns"][0], c["columns"][1]) for c in doc["cells"]]
        true_rects = [(r, r + 1, c, c + 1) for r in range(3) for c in range(4)]
        self.assertGreaterEqual(compute_grits_top(pred_rects, (3, 4), true_rects, (3, 4)), 0.98)

        # CAD overflow (> 50 000 segments) degrades cleanly to unobserved (never zero).
        overflow_ops = {"channel_a_status": "unobserved", "channel_a_segments": []}
        self.assertEqual(normalize_channel_a_segments(overflow_ops).status, "unobserved")
        too_many = {"channel_a_status": "ok", "channel_a_segments": [segs[0]] * 50_001}
        self.assertEqual(normalize_channel_a_segments(too_many).status, "unobserved")

    def test_tsr_02_channel_b_rgb_stamp_suppression_dashed_and_spanning_tree(self) -> None:
        xs = [40, 140, 260, 380, 480]
        ys = [40, 80, 120, 160, 200]
        im = _draw_table_image(xs, ys, dashed_rows={1, 2}, broken_v={(1, 2), (2, 2)}, stamp_box=(200, 60, 330, 180))
        ev = extract_cv_lines(im, dpi=150)
        self.assertTrue(ev.branch_b_summary["stamp_suppressed"])
        self.assertEqual(len(ev.x_axes), 5)
        self.assertEqual(len(ev.y_axes), 5)
        # Verify dashed horizontal lines and broken vertical segments retain positive probability.
        self.assertGreater(ev.h_probs[1][1], 0.5)
        self.assertGreater(ev.v_probs[1][2], 0.5)

    def test_tsr_03_dense_20x50_strip_tiling_grits_and_milp_p99(self) -> None:
        n_rows, n_cols = 50, 20
        # Narrow column 0 (15 px wide) protected from merging.
        x_axes = [0.0, 15.0] + [15.0 + 38.0 * i for i in range(1, n_cols)]
        y_axes = [24.0 * r for r in range(n_rows + 1)]
        row_bounds = [(y_axes[r], y_axes[r + 1]) for r in range(n_rows)]
        strips = plan_row_strips(
            (0.0, 0.0, x_axes[-1], y_axes[-1]),
            row_bounds,
            trigger_rows=35,
            strip_rows=22,
            overlap_rows=5,
            header_rows=2,
        )
        self.assertGreaterEqual(len(strips), 3)
        # Subsequent strips prepend the 2 header rows.
        self.assertEqual(strips[1].global_row_indices[:2], (0, 1))
        self.assertEqual(strips[1].start_row, 17)

        tokens = [
            Token(token_id=f"idx-{r}", box=(3.0, y_axes[r] + 5.0, 12.0, y_axes[r] + 18.0), text=str(r + 1))
            for r in range(n_rows)
        ]
        fused_x = fuse_axes([], [], x_axes, [], axis_kind="x", tokens=tokens, dpi=150, n_rows=n_rows)
        self.assertEqual(len(fused_x), n_cols + 1)

        # Build strong 50x20 scores (1000 cells) with a spanning header row 0 across cols 0..2.
        h_scores = [[3.0 for _ in range(n_cols)] for _ in range(n_rows - 1)]
        v_scores = [[3.0 for _ in range(n_cols - 1)] for _ in range(n_rows)]
        v_scores[0][0] = -3.0
        v_scores[0][1] = -3.0
        timings: list[float] = []
        last_res = None
        for _ in range(20):
            last_res = solve_rectangular_tiling(h_scores, v_scores)
            timings.append(last_res.time_ms / 1000.0)
        timings.sort()
        p99 = timings[int(0.99 * (len(timings) - 1))]
        self.assertLessEqual(p99, 2.0)
        assert last_res is not None
        true_rects = (
            [(0, 1, 0, 3)]
            + [(0, 1, c, c + 1) for c in range(3, n_cols)]
            + [(r, r + 1, c, c + 1) for r in range(1, n_rows) for c in range(n_cols)]
        )
        self.assertGreaterEqual(
            compute_grits_top(last_res.rectangles, (n_rows, n_cols), true_rects, (n_rows, n_cols)), 0.95
        )

    def test_tsr_04_borderless_docstrum_banner_rivers_mad_and_wrap(self) -> None:
        toks = [
            # Wide banner spanning > 60% width continuously.
            Token("b1", (20, 10, 160, 24), "Section"),
            Token("b2", (166, 10, 320, 24), "Header"),
            Token("b3", (326, 10, 480, 24), "Overview"),
            # Body rows with clear Breuel rivers (>= 1.8 s_word).
            Token("r1c0", (20, 40, 80, 54), "Item1"),
            Token("r1c1", (160, 40, 250, 54), "Alpha"),
            Token("r1c2", (360, 40, 420, 54), "10,00"),
            # Wrapped continuation line under col 1 (<= 1.25 dy_line).
            Token("r1c1w", (160, 58, 240, 72), "cont"),
            Token("r2c0", (20, 86, 80, 100), "Item2"),
            Token("r2c1", (160, 86, 250, 100), "Beta"),
            Token("r2c2", (360, 86, 420, 100), "20,00"),
            Token("r3c0", (20, 114, 80, 128), "Item3"),
            Token("r3c1", (160, 114, 250, 128), "Gamma"),
            Token("r3c2", (360, 114, 420, 128), "30,00"),
        ]
        res = detect_borderless_grid(toks, region_box=(10, 0, 500, 140))
        self.assertEqual(res.status, "ok")
        self.assertTrue(res.passed_alignment_test)
        self.assertEqual(len(res.rivers), 2)
        self.assertIn(0, res.banner_rows)
        self.assertLessEqual(res.mad, 0.4 * res.h_med)
        # Wrapped line merged into row 1 -> banner + 3 body rows = 4 rows -> 5 y-axes.
        self.assertEqual(len(res.y_axes), 5)

    def test_tsr_05_multi_table_splitting_and_parametric_archetypes(self) -> None:
        toks = [
            Token("t1a", (20, 20, 120, 34), "A1"),
            Token("t1b", (20, 40, 120, 54), "A2"),
            # Vertical gap = 70 px >= 2.0 * 14 px.
            Token("t2a", (20, 124, 120, 138), "B1"),
            Token("t2b", (20, 144, 120, 158), "B2"),
        ]
        regions = split_merged_tables((0, 0, 300, 220), [], toks, gap_factor=2.0)
        self.assertEqual(len(regions), 2)

        # Caller-supplied mm geometry for corner title block (zero hardcoded standard constants in core).
        dpi = 300
        mm_to_px = dpi / 25.4
        cfg = ArchetypeConfig(corner_block_specs_mm=((185.0, 55.0), (185.0, 40.0)), size_tolerance=0.04)
        pw, ph = 2480.0, 3508.0
        tb_w, tb_h = 185.0 * mm_to_px, 55.0 * mm_to_px
        self.assertEqual(
            classify_archetype((pw - tb_w, ph - tb_h, pw, ph), (pw, ph), dpi=dpi, rows=5, cols=6, config=cfg),
            "corner_title_block",
        )
        self.assertEqual(
            classify_archetype((10, 10, 400, 100), (pw, ph), dpi=dpi, rows=2, cols=2, has_border=True, config=cfg),
            "boxed_metadata_kv",
        )
        self.assertEqual(
            classify_archetype(
                (10, 3000, 600, 3200),
                (pw, ph),
                dpi=dpi,
                rows=3,
                cols=2,
                has_border=False,
                is_bottom_zone=True,
                token_density=0.1,
                config=cfg,
            ),
            "signature_block",
        )
        self.assertEqual(
            classify_archetype((10, 200, 1200, 1200), (pw, ph), dpi=dpi, rows=12, cols=8, has_border=True, config=cfg),
            "data_grid",
        )
        self.assertEqual(
            classify_archetype((10, 200, 300, 260), (pw, ph), dpi=dpi, rows=1, cols=5, has_border=False, config=cfg),
            "auxiliary_table",
        )

    def test_tsr_06_nested_tables_depth_3_and_frozen_address_v1(self) -> None:
        self.assertEqual(
            hashlib.sha256((ROOT / "schemas/v1/address.json").read_bytes()).hexdigest(),
            "7f36131573bc5b2e27920835f9d3b07cfe4b38a8134b2bf886b3dd68749e285b",
        )
        nested_addr = build_cell_address({"part": "ocr1"}, table_path=("t0", "t1", "t2", "t3"), row=1, col=2)
        self.assertEqual(nested_addr["selector"]["kind"], "nested_table_cell")
        self.assertEqual(nested_addr["selector"]["path"], ["t0", "t1", "t2", "t3", "r1", "c2"])
        ADDRESS_SCHEMA.validate(nested_addr)

        def _nest(cell_doc, _ctoks, depth):
            if cell_doc["rows"][0] == 0 and cell_doc["columns"][0] == 0:
                if depth > ruled.MAX_NESTED_DEPTH:
                    return [{"table_id": f"n{depth}"}]
                sub, _ = ruled.recognize_table_grid(
                    table_id=f"n{depth}",
                    page_size_px=(200, 200),
                    explicit_x_axes=[0, 50, 100],
                    explicit_y_axes=[0, 30, 60],
                    table_path=[f"t{i}" for i in range(depth + 1)],
                    nested_depth=depth,
                    nested_extractor=_nest,
                )
                return [sub]
            return []

        root_doc, _ = ruled.recognize_table_grid(
            table_id="t0",
            page_size_px=(200, 200),
            explicit_x_axes=[0, 80, 160],
            explicit_y_axes=[0, 60, 120],
            nested_depth=0,
            nested_extractor=_nest,
        )
        validate_tsr_grid_schema(root_doc)
        # Depth 3 exists and depth 4 triggers nested_depth_exceeded gap.
        lvl1 = root_doc["cells"][0]["nested_tables"][0]
        lvl2 = lvl1["cells"][0]["nested_tables"][0]
        lvl3 = lvl2["cells"][0]["nested_tables"][0]
        self.assertEqual(lvl3["nested_depth"], 3)
        self.assertEqual(lvl3["cells"][0]["address"]["selector"]["kind"], "nested_table_cell")
        self.assertIn("nested_depth_exceeded", lvl3["gaps"])

    def test_tsr_07_ink_aware_unary_sign_gluing_and_zero_token_loss(self) -> None:
        # Without strong wall: unary minus glues to number -> zero sign inversions.
        toks = [Token(1, (10, 10, 18, 24), "−"), Token(2, (22, 10, 60, 24), "42,50")]
        glued = glue_unary_signs(toks, v_wall_strength_fn=lambda *_: 0.1, wall_threshold=0.5)
        self.assertEqual(len(glued), 1)
        self.assertEqual(glued[0].text, "−42,50")
        self.assertEqual(glued[0].all_ids(), (1, 2))

        # With strong wall >= 0.5: MUST NOT glue across cell boundary.
        not_glued = glue_unary_signs(toks, v_wall_strength_fn=lambda *_: 0.85, wall_threshold=0.5)
        self.assertEqual(len(not_glued), 2)

        # Ambiguous boundary token triggers unassigned_gap + EvidenceBundle with 0 silent drops.
        im = Image.new("RGB", (240, 120), (255, 255, 255))
        cells = [
            {"box_px": [10, 10, 100, 60]},
            {"box_px": [100, 10, 190, 60]},
        ]
        amb_tok = Token(9, (80, 20, 120, 40), "99")
        far_tok = Token(10, (205, 85, 230, 105), "7")
        ares = assign_tokens_ink_aware(cells, [amb_tok, far_tok], page_image=im, dpi=300)
        self.assertEqual(len(ares.unassigned_gaps), 2)
        self.assertEqual(len(ares.evidence_bundles), 2)
        self.assertTrue(all(g.evidence_bundle_id is not None for g in ares.unassigned_gaps))

    def test_tsr_08_six_hard_invariants_uir_and_four_states(self) -> None:
        im = _draw_table_image([10, 130, 250], [10, 80, 150])
        draw = ImageDraw.Draw(im)
        # Draw a solid dark glyph blob (144+ px) inside cell (0,1) which has NO token -> forces gap!
        draw.rectangle((150, 35, 162, 47), fill=(15, 15, 15))
        toks = [Token(1, (30, 32, 70, 52), "0")]
        doc, bundles = ruled.recognize_table_grid(
            image=im,
            tokens=toks,
            dpi=150,
        )
        # Cell (0,0) numeric "0" MUST be state="value", decimal_value="0".
        self.assertEqual(doc["cells"][0]["state"], "value")
        self.assertEqual(doc["cells"][0]["decimal_value"], "0")
        # Cell (0,1) has uncovered ink (>0.015 / CC>=25) -> MUST NOT stay "empty", forced to gap!
        self.assertEqual(doc["cells"][1]["state"], "gap")
        self.assertEqual(doc["cells"][1]["gap_code"], "uncovered_ink_ocr_miss")
        self.assertIsNotNone(doc["cells"][1]["evidence_bundle_id"])
        self.assertTrue(bundles)
        self.assertIn("uir_exceeded", doc["invariants"]["violations"])

        # Mutation checks: tiling, monotonic axes, span balance, token conservation.
        bad = json.loads(json.dumps(doc))
        bad["cells"][0]["columns"] = [0, 2]
        rep = verify_tsr_grid(bad, input_token_ids=[1], enforce_schema=False)
        self.assertFalse(rep.checks["tiling"])
        self.assertFalse(rep.checks["span_balance"])
        self.assertIn("tsr_topology_invalid", rep.violations)

        bad_ax = json.loads(json.dumps(doc))
        bad_ax["x_axes_px"] = [0, 2, 240]
        rep_ax = verify_tsr_grid(bad_ax, input_token_ids=[1], enforce_schema=False)
        self.assertFalse(rep_ax.checks["monotonic_axes"])

        rep_tok = verify_tsr_grid(json.loads(json.dumps(doc)), input_token_ids=[1, 999], enforce_schema=False)
        self.assertFalse(rep_tok.checks["token_conservation"])

    def test_tsr_09_onnx_manifests_highs_mock_timeout_and_bwrap_trainer(self) -> None:
        verified = verify_tsr_manifests()
        self.assertEqual(len(verified), 5)
        rt = TsrOnnxRuntime(ort_module=None)
        self.assertEqual(set(rt.list_models()), {"pp_doclayout_v3", "docling_layout_heron", "tatr_v1_1_all", "lore"})
        with patch.dict("sys.modules", {"onnxruntime": None}):
            res_curved = run_tatr_striped(rt, None, (0, 0, 200, 200), curved=True)
        self.assertEqual(res_curved.model_id, "lore")
        self.assertEqual(res_curved.status, "ORT_UNAVAILABLE")

        # Mock HiGHS verifies exact 8 inequalities per internal vertex + McCormick + timeout fallback.
        mock_mod = _MockHighsModule(timeout=False)
        h_s = [[2.0, 2.0], [2.0, 2.0]]
        v_s = [[2.0], [2.0], [2.0]]
        res_hi = solve_rectangular_tiling(h_s, v_s, highspy_module=mock_mod)
        self.assertEqual(res_hi.backend, "highs")
        assert mock_mod.last is not None
        self.assertEqual(mock_mod.last.options["threads"], 1)
        self.assertEqual(mock_mod.last.options["time_limit"], 1.5)
        self.assertEqual(res_hi.vertex_constraints, 8 * 2 * 1)
        self.assertEqual(res_hi.mccormick_constraints, 3 * (2 * 1 + 2 * 1))

        mock_to = _MockHighsModule(timeout=True)
        res_fb = solve_rectangular_tiling(h_s, v_s, highspy_module=mock_to)
        self.assertEqual(res_fb.backend, "dcel_fallback")
        self.assertTrue(res_fb.degraded_grid)

        # D15 cohort leak rejection + real bwrap CPU training.
        with self.assertRaisesRegex(ValueError, "cohort_leak"):
            train_edge_classifier([{"features": [0.5] * 14, "label": 1, "cohort": "evaluation"}])

        samples = []
        for i in range(24):
            pos = i % 2 == 0
            feats = [
                0.95 if pos else 0.05,
                1.0,
                0.9 if pos else 0.1,
                0.85 if pos else 0.15,
                0.0,
                0.85 if pos else 0.1,
                0.9 if pos else 0.1,
                0.0,
                0.02 if pos else 0.65,
                0.1 if pos else 0.9,
                0.8 if pos else 0.1,
                0.9 if pos else 0.2,
                0.7,
                1.0 if pos else 0.0,
            ]
            samples.append({"features": feats, "label": 1 if pos else 0, "cohort": "synthetic"})
        if shutil.which("bwrap") is None:
            self.skipTest("bubblewrap not installed in this environment")
        with Scratch() as tmp:
            ds_dir = Path(tmp) / "ds"
            out_dir = Path(tmp) / "out"
            ds_dir.mkdir()
            raw = json.dumps({"edges": samples}).encode("utf-8")
            (ds_dir / "samples.json").write_bytes(raw)
            (ds_dir / "manifest.json").write_text(
                json.dumps(
                    {"samples_file": "samples.json", "samples_sha256": hashlib.sha256(raw).hexdigest(), "epochs": 80}
                ),
                encoding="utf-8",
            )
            model = train_tsr_weights_in_bwrap(ds_dir, out_dir, allow_system_python=True)
        self.assertEqual(model["sandbox"]["backend"], "bwrap")
        self.assertTrue(model["sandbox"]["cpu_only"])
        self.assertEqual(len(model["classifier"]["weights"]), 14)
        self.assertLess(model["classifier"]["loss_after"], model["classifier"]["loss_before"])
        self.assertEqual(model["classifier"]["feature_names"], list(EDGE_FEATURE_NAMES))
        self.assertTrue(6.0 <= model["fusion"]["weights"]["beta_tok"] <= 8.0)
        self.assertTrue(0.6 <= model["fusion"]["weights"]["gamma_cont"] <= 1.0)

    def test_tsr_10_control_109_fields_closure_gate(self) -> None:
        # Multi-archetype synthetic 109-field control suite covering ruled, dashed, stamped, unary-signed, and borderless.
        total_fields = 0
        closed_fields = 0
        sign_inversions = 0
        token_drops = 0

        # Part 1: 99 fields in a 33x3 stamped dashed table with narrow index col & unary signed values.
        xs = [20, 60, 180, 300]
        ys = [20 + 28 * r for r in range(34)]
        tokens_1: list[Token] = []
        expected_1: dict[tuple[int, int], str] = {}
        tid = 1
        for r in range(33):
            y_mid = ys[r] + 7
            tokens_1.append(Token(tid, (xs[0] + 6, y_mid, xs[0] + 24, y_mid + 14), str(r + 1)))
            expected_1[(r, 0)] = str(r + 1)
            tid += 1
            tokens_1.append(Token(tid, (xs[1] + 8, y_mid, xs[1] + 70, y_mid + 14), f"Item{r}"))
            expected_1[(r, 1)] = f"Item{r}"
            tid += 1
            if r % 3 == 0:
                tokens_1.append(Token(tid, (xs[2] + 8, y_mid, xs[2] + 15, y_mid + 14), "−"))
                tid += 1
                tokens_1.append(Token(tid, (xs[2] + 19, y_mid, xs[2] + 75, y_mid + 14), f"{r + 1},50"))
                expected_1[(r, 2)] = f"-{r + 1}.50"
                tid += 1
            else:
                tokens_1.append(Token(tid, (xs[2] + 8, y_mid, xs[2] + 75, y_mid + 14), f"{r * 10},25"))
                expected_1[(r, 2)] = f"{r * 10}.25"
                tid += 1
        ops_1 = {
            "channel_a_status": "ok",
            "channel_a_segments": (
                [
                    {
                        "o": "H",
                        "x0": xs[0] * 500,
                        "y0": y * 500,
                        "x1": xs[-1] * 500,
                        "y1": y * 500,
                        "t": 500,
                        "k": "stroke",
                        "d": r % 2 == 1,
                        "z": 1,
                    }
                    for r, y in enumerate(ys)
                ]
                + [
                    {
                        "o": "V",
                        "x0": x * 500,
                        "y0": ys[0] * 500,
                        "x1": x * 500,
                        "y1": ys[-1] * 500,
                        "t": 500,
                        "k": "stroke",
                        "d": False,
                        "z": 2,
                    }
                    for x in xs
                ]
            ),
        }
        doc_1, _ = ruled.recognize_table_grid(
            operators=ops_1,
            tokens=tokens_1,
            dpi=144,
            pdf_to_px=lambda xp, yp: (xp * 2.0, yp * 2.0),
            page_size_px=(400, 1050),
        )
        self.assertTrue(doc_1["invariants"]["passed"])
        token_drops += len(doc_1["unassigned_gaps"])
        by_pos = {(c["rows"][0], c["columns"][0]): c for c in doc_1["cells"]}
        for pos, want in expected_1.items():
            total_fields += 1
            cell = by_pos.get(pos)
            if cell is None:
                continue
            got = cell["decimal_value"] if cell["decimal_value"] is not None else cell["text"]
            if want.startswith("-") and got and not got.startswith("-"):
                sign_inversions += 1
            if got == want:
                closed_fields += 1

        # Part 2: 10 fields in a borderless table (5 rows x 2 cols) -> total 109 fields.
        bl_toks: list[Token] = []
        for r in range(5):
            yb = 30 + r * 28
            bl_toks.append(Token(f"b{r}0", (20, yb, 90, yb + 14), f"Key{r}"))
            bl_toks.append(Token(f"b{r}1", (180, yb, 260, yb + 14), f"{r * 5},00"))
        doc_2, _ = ruled.recognize_table_grid(tokens=bl_toks, page_size_px=(320, 200), dpi=150)
        self.assertTrue(doc_2["invariants"]["passed"])
        token_drops += len(doc_2["unassigned_gaps"])
        by_pos2 = {(c["rows"][0], c["columns"][0]): c for c in doc_2["cells"]}
        for r in range(5):
            total_fields += 2
            c0, c1 = by_pos2.get((r, 0)), by_pos2.get((r, 1))
            if c0 and c0["text"] == f"Key{r}":
                closed_fields += 1
            if c1 and c1["decimal_value"] == f"{r * 5}.00":
                closed_fields += 1

        self.assertEqual(total_fields, 109)
        self.assertEqual(token_drops, 0)
        self.assertEqual(sign_inversions, 0)
        self.assertGreaterEqual(closed_fields, 92, f"closed={closed_fields}/109")


if __name__ == "__main__":
    unittest.main()
