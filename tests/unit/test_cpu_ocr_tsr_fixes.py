"""Focused unit tests for CPU PDF/OCR fixes, TSR bundle wiring, and D15 TSR dataset pipeline."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from adapters.ocr.arbitration.cell_retry import _is_word_within_padded_cell
from adapters.ocr.arbitration.reading_arbiter import should_prefer_retry
from adapters.ocr.detection.channels.cv_morph import _segment_prob_along_axis
from adapters.ocr.detection.milp.milp_tiling import FusionWeights, score_grid_edges
from adapters.ocr.engines.critic_v2 import MultiTaskCellCriticV2Model
from adapters.ocr.engines.model_loader import ModelLoadError, ModelLoadPolicy
from adapters.ocr.service.local_table import _resolve_table_orchestrator
from adapters.ocr.verification.cell_clean import CellCleanPolicy, strip_cell_borders
from ops.scratch import Scratch
from tools.learning.tsr_dataset import _label_single_edge, write_tsr_edge_dataset


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _make_tsr_registry(root: Path, *, admission: str = "reviewed-shadow", bias: float = -0.9) -> Path:
    model = MultiTaskCellCriticV2Model()
    tsr_doc = {
        "schema": "tsr-edge-model/1",
        "classifier": {"weights": [0.15] * 14, "bias": bias},
        "fusion": {"weights": {"gamma_cont": 0.72}},
    }
    files = {
        "critic_v2.weights.bin": model.to_canonical_bytes(),
        "critic_v2.manifest.json": (json.dumps(model.metadata_dict(), sort_keys=True) + "\n").encode("utf-8"),
        "tsr_edge_model.json": (json.dumps(tsr_doc, sort_keys=True) + "\n").encode("utf-8"),
    }
    manifest_bytes = (
        json.dumps(
            {
                "v": 1,
                "engine": "multitask-critic",
                "task": "critic_v2",
                "admission": admission,
                "files": {k: _sha(v) for k, v in files.items()},
            },
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")
    ver = _sha(manifest_bytes)
    vdir = root / "models" / "multitask-critic" / "critic_v2" / ver
    vdir.mkdir(parents=True, exist_ok=True)
    for name, raw in files.items():
        (vdir / name).write_bytes(raw)
    (vdir / "manifest.json").write_bytes(manifest_bytes)
    state = {
        "v": 1,
        "catalog_epoch": 2,
        "catalog": {"critic_v2": {"engine": "multitask-critic", "task": "critic_v2", "version": ver}},
    }
    (root / "state.json").write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
    return vdir


class CpuOcrAndTsrFixesTests(unittest.TestCase):
    def test_segment_prob_rejects_bridged_spanned_row_and_keeps_solid_wall(self) -> None:
        w, h = 40, 10
        # Bridged spanned row: only outer ends (x=0..1 and x=38..39) have ink; closed mask is solid.
        raw_bridged = bytearray([255] * (w * h))
        closed_solid = bytearray([0] * (w * h))
        for y in range(h):
            for x in (0, 1, w - 2, w - 1):
                raw_bridged[y * w + x] = 0
        p_bridged = _segment_prob_along_axis(
            bytes(raw_bridged), closed_solid, w, h, 5, 0, w, orient="H", tokens=(), h_row=12.0
        )
        self.assertLess(p_bridged, 0.50)

        # Text-cutting bridged wall: interior ink present but high token cut ratio.
        raw_mid = bytearray(raw_bridged)
        for x in range(8, 22):
            raw_mid[5 * w + x] = 0
        cut_tok = [(1, (10.0, 0.0, 30.0, 10.0), "TEXT")]
        p_cut = _segment_prob_along_axis(
            bytes(raw_mid), closed_solid, w, h, 5, 0, w, orient="H", tokens=cut_tok, h_row=12.0
        )
        self.assertLess(p_cut, 0.50)

        # Solid continuous wall stays high confidence.
        p_solid = _segment_prob_along_axis(
            bytes(closed_solid), closed_solid, w, h, 5, 0, w, orient="H", tokens=(), h_row=12.0
        )
        self.assertGreaterEqual(p_solid, 0.95)

    def test_score_grid_edges_applies_full_tok_penalty_on_bridged_prob(self) -> None:
        xs, ys = [0.0, 100.0, 200.0], [0.0, 40.0]
        toks = [(1, (80.0, 5.0, 120.0, 35.0), "SPAN")]
        _h_b, v_bridged = score_grid_edges(xs, ys, cv_v_probs=[[0.99, 0.85, 0.99]], tokens=toks)
        _h_s, v_solid = score_grid_edges(xs, ys, cv_v_probs=[[0.99, 0.99, 0.99]], tokens=toks)
        self.assertLess(v_bridged[0][0], 0.0)
        self.assertGreater(v_solid[0][0], v_bridged[0][0])

    def test_resolve_table_orchestrator_fail_closed_and_gamma_cont(self) -> None:
        default_orch = _resolve_table_orchestrator()
        self.assertIsNone(default_orch.fusion_weights.edge_weights)

        fw = FusionWeights.from_tsr_edge_model(
            {"classifier": {"weights": [0.1] * 14, "bias": -0.5}, "fusion": {"weights": {"gamma_cont": 0.8}}}
        )
        self.assertAlmostEqual(fw.gamma_cont, 0.8)

        with Scratch() as work_dir:
            reg = Path(work_dir) / "reg"
            reg.mkdir()
            _make_tsr_registry(reg, admission="synthetic-shadow", bias=-0.9)
            with self.assertRaises(ModelLoadError):
                _resolve_table_orchestrator(registry_root=reg)
            orch = _resolve_table_orchestrator(
                registry_root=reg, model_load_policy=ModelLoadPolicy(allow_synthetic_shadow=True)
            )
            self.assertEqual(len(orch.fusion_weights.edge_weights or ()), 14)
            self.assertAlmostEqual(orch.fusion_weights.edge_bias, -0.9)
            self.assertAlmostEqual(orch.fusion_weights.gamma_cont, 0.72)

    def test_is_word_within_padded_cell_accepts_pad_touch_and_rejects_outside(self) -> None:
        cell = (100, 200, 200, 260)
        # Word overlaps cell interior and extends slightly into synthetic 16px white pad margin.
        self.assertTrue(_is_word_within_padded_cell((92.0, 204.0, 125.0, 240.0), cell, 16.0, 16.0, 4.0))
        # Word completely outside cell interior is rejected even inside pad margin.
        self.assertFalse(_is_word_within_padded_cell((84.0, 204.0, 95.0, 240.0), cell, 16.0, 16.0, 4.0))

    def test_strip_cell_borders_removes_thin_vertical_fragment(self) -> None:
        im = Image.new("L", (120, 80), 255)
        draw = ImageDraw.Draw(im)
        # Thin 2px vertical border fragment on left edge covering 35% of cell height (28px).
        draw.rectangle((1, 50, 2, 77), fill=0)
        # Interior glyph block should remain untouched.
        draw.rectangle((45, 30, 60, 50), fill=0)
        cleaned, flags = strip_cell_borders(im, policy=CellCleanPolicy())
        self.assertTrue(flags["left"])
        self.assertEqual(cleaned.getpixel((1, 60)), 255)
        self.assertEqual(cleaned.getpixel((52, 40)), 0)

    def test_should_prefer_retry_inline_dash_separation(self) -> None:
        self.assertTrue(should_prefer_retry("Монтаж -12 шт.", "Монтаж - 12 шт."))
        self.assertFalse(should_prefer_retry("Монтаж -12 шт.", "Монтаж - 13 шт."))
        self.assertFalse(should_prefer_retry("Монтаж 12 шт.", "Монтаж 12 шт."))

    def test_tsr_dataset_edge_labeling_and_d15_guard(self) -> None:
        boxes = [(0.0, 0.0, 100.0, 100.0), (100.0, 0.0, 200.0, 100.0)]
        self.assertEqual(_label_single_edge("V", 100.0, 0.0, 100.0, boxes, tol=4.0), 1)
        self.assertEqual(_label_single_edge("V", 50.0, 0.0, 100.0, boxes, tol=4.0), 0)

        with Scratch() as work_dir:
            out_dir = Path(work_dir) / "ds"
            sample_rows = [
                {
                    "family_id": "dev_unit_fam_001",
                    "cohort": "development",
                    "split": "train",
                    "features": [0.5] * 14,
                    "label": 1,
                    "weight": "1.0",
                }
            ]
            manifest = write_tsr_edge_dataset(out_dir, sample_rows, dataset_id="unit-tsr-ds")
            self.assertEqual(manifest["sample_count"], 1)
            self.assertTrue((out_dir / "edges.jsonl.gz").is_file())
            self.assertTrue((out_dir / "envelope.json").is_file())
            self.assertTrue((out_dir / "manifest.json").is_file())

            # Validation family leak must fail closed (if corpus/snapshots exists).
            val_dir = Path("corpus/snapshots")
            if val_dir.is_dir():
                from tools.eval.snapshots import load_archive

                first_val_fam = load_archive(val_dir, recursive=True)[0]["family_id"]
                with self.assertRaisesRegex(ValueError, "validation_family_leak_in_tsr"):
                    write_tsr_edge_dataset(
                        Path(work_dir) / "bad_ds",
                        [{**sample_rows[0], "family_id": first_val_fam}],
                        dataset_id="bad-tsr-ds",
                        validation_snapshots_dir=val_dir,
                    )


if __name__ == "__main__":
    unittest.main()
