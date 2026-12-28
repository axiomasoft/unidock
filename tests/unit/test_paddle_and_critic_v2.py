"""Unit tests for PP-OCRv6 runner, homoglyph-free dict, 2nd voice, and MultiTaskCellCriticV2."""

from __future__ import annotations

import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from adapters.ocr.cascade.cascade import CascadePolicy, CascadeRouter, CascadeScheme
from adapters.ocr.engines.critic_v2 import (
    CRITIC_IMAGE_HEIGHT,
    CRITIC_IMAGE_WIDTH,
    CRITIC_META_FEATURE_NAMES,
    DEFECT_HEAD_NAMES,
    MultiTaskCellCriticV2Model,
    compute_auroc,
    compute_ece,
    extract_meta_features,
    fit_temperature_a,
    focal_bce_loss,
    kendall_gal_cipolla_loss,
    preprocess_rgb_crop,
)
from adapters.ocr.engines.paddle_runner import (
    LATIN_HOMOGLYPHS,
    REQUIRED_DICT_SYMBOLS,
    PaddleOcrV6Runner,
    build_tesseract_second_voice_cmd,
    decode_ctc_logits,
    detect_mixed_script,
    load_cyrillic_dictionary,
    select_cpu_backend,
    select_l1_recognizer,
    verify_paddle_manifests,
)
from adapters.ocr.engines.registry import (
    EngineRequest,
    MultiTaskCriticV2Engine,
    PaddleEngine,
    default_registry,
)

ROOT = Path(__file__).resolve().parents[2]


def _make_crop(text_color: str = "black", bg: str = "white", *, draw_line: bool = False) -> Image.Image:
    img = Image.new("RGB", (160, 40), bg)
    draw = ImageDraw.Draw(img)
    draw.rectangle((10, 12, 120, 28), outline=text_color, width=2)
    if draw_line:
        draw.line((0, 20, 160, 20), fill="red", width=2)
    return img


class PaddleRunnerAndDictTests(unittest.TestCase):
    def test_manifests_and_homoglyph_free_dictionary(self) -> None:
        verified = verify_paddle_manifests()
        self.assertIn("manifest.json", verified)
        self.assertIn("cyrillic_dict.txt", verified)
        self.assertGreaterEqual(len(verified), 7)

        vocab = load_cyrillic_dictionary()
        self.assertEqual(vocab[0], "")  # CTC blank
        self.assertFalse(set(vocab) & LATIN_HOMOGLYPHS)
        for sym in REQUIRED_DICT_SYMBOLS:
            self.assertIn(sym, vocab)

    def test_mixed_script_and_backend_selection(self) -> None:
        self.assertTrue(detect_mixed_script("А12B"))
        self.assertFalse(detect_mixed_script("А12Б"))
        self.assertFalse(detect_mixed_script("123,45"))

        x86_ov = select_cpu_backend("x86_64", has_openvino=True, has_ort=True)
        self.assertEqual((x86_ov.backend, x86_ov.precision, x86_ov.fallback_used), ("openvino_fp32", "fp32", False))
        x86_ort = select_cpu_backend("x86_64", has_openvino=False, has_ort=True)
        self.assertEqual((x86_ort.backend, x86_ort.fallback_used), ("onnxruntime_cpu", True))
        arm = select_cpu_backend("aarch64", has_openvino=True, has_ort=True)
        self.assertEqual((arm.backend, arm.precision), ("onnxruntime_cpu", "fp32"))
        with self.assertRaisesRegex(ValueError, "static_int8_forbidden"):
            select_cpu_backend("x86_64", precision="int8")

    def test_eslav_v5_fallback_trigger(self) -> None:
        self.assertEqual(select_l1_recognizer(0.025, 0.022), "pp_ocrv6_rec_cyrillic")
        self.assertEqual(select_l1_recognizer(0.028, 0.022), "eslav_pp_ocrv5_mobile_rec")

    def test_ctc_logits_and_conditional_second_voice(self) -> None:
        vocab = ("", "1", "2", ",", "А", "B")
        # High-margin prediction: second voice MUST NOT trigger.
        hi_logits = [[0.0, 9.0, 0.0, 0.0, 0.0, 0.0], [0.0, 0.0, 0.0, 9.0, 0.0, 0.0], [0.0, 0.0, 9.0, 0.0, 0.0, 0.0]]
        decoded_hi = decode_ctc_logits(hi_logits, vocab)
        self.assertEqual(decoded_hi.text, "1,2")
        self.assertGreater(decoded_hi.min_margin, 0.9)
        self.assertEqual(len(decoded_hi.logits), 3)
        self.assertEqual(len(decoded_hi.logits[0]), len(vocab))

        # Low-margin prediction: second voice MUST trigger.
        lo_logits = [[0.0, 1.0, 0.9, 0.0, 0.0, 0.0], [0.0, 0.0, 9.0, 0.0, 0.0, 0.0]]
        calls: list[str] = []

        def _sv(_im, engine_id):
            calls.append(engine_id)
            return {"text": "12", "confidence": 0.91, "alternatives": ["12", "22"]}

        img = _make_crop()
        runner = PaddleOcrV6Runner(
            det_fn=lambda _i: [(0, 0, 100, 40)],
            rec_fn=lambda _i: hi_logits,
            second_voice_fn=_sv,
            preferred_second_voice="parseq_ru",
        )
        runner.vocab = vocab
        res_hi = runner.run(img)
        self.assertEqual(res_hi.status, "OK")
        self.assertEqual(res_hi.second_voice_calls, 0)
        self.assertEqual(calls, [])

        runner_lo = PaddleOcrV6Runner(
            det_fn=lambda _i: [(0, 0, 100, 40)],
            rec_fn=lambda _i: lo_logits,
            second_voice_fn=_sv,
            preferred_second_voice="parseq_ru",
        )
        runner_lo.vocab = vocab
        res_lo = runner_lo.run(img)
        self.assertEqual(res_lo.status, "OK")
        self.assertEqual(res_lo.second_voice_calls, 1)
        self.assertEqual(res_lo.words[0]["second_voice"]["reason"], "low_ctc_margin")
        self.assertEqual(calls, ["parseq_ru"])

        # Tesseract 5.5.5 single-line choice-mode flags.
        cmd = build_tesseract_second_voice_cmd("/data/line.png")
        self.assertEqual(cmd[-6:], ["--oem", "1", "--psm", "7", "-c", "lstm_choice_mode=2"])

    def test_paddle_engine_fails_closed_without_runtime_or_weights(self) -> None:
        img = _make_crop()
        eng = PaddleEngine()
        res = eng.run(EngineRequest("a" * 64, 1, None, 300, None, img))
        self.assertEqual(res.status, "ENGINE_UNAVAILABLE")
        self.assertIn(res.gaps[0], ("paddle_runtime_unavailable", "paddle_weights_unavailable"))

    def test_paddle_onnx_yml_loader_and_missing_weights_discovery(self) -> None:
        from adapters.ocr.engines.paddle_onnx import discover_paddle_weights, load_yml_character_dict
        from ops.scratch import Scratch

        with Scratch() as tmp:
            root = Path(tmp)
            self.assertIsNone(discover_paddle_weights(root))
            yml = root / "inference.yml"
            yml.write_text(
                "PostProcess:\n  character_dict:\n  - '1'\n  - 'А'\n  - ''''\n  - ','\n",
                encoding="utf-8",
            )
            vocab = load_yml_character_dict(yml)
            self.assertEqual(vocab, ("", "1", "А", "'", ",", " "))
            runner = PaddleOcrV6Runner(weights_dir=root, has_openvino=False, has_ort=True)
            res = runner.run(_make_crop())
            self.assertEqual(res.status, "WEIGHTS_UNAVAILABLE")
            self.assertIn("paddle_weights_unavailable", res.gaps)

    def test_multiline_crop_splitter_and_aggregation(self) -> None:
        from unittest.mock import patch

        from adapters.ocr.engines.paddle_onnx import (
            MultilineCropPolicy,
            PaddleOnnxSessions,
            PaddleWeightsLayout,
            split_multiline_crop_strips,
        )

        # Synthetic 2-line cell with solid dark outer frame borders.
        img = Image.new("RGB", (180, 72), "white")
        draw = ImageDraw.Draw(img)
        draw.rectangle((0, 0, 179, 71), outline="black", width=2)
        draw.rectangle((16, 12, 120, 26), fill="black")
        draw.rectangle((16, 44, 140, 58), fill="black")

        strips = split_multiline_crop_strips(img, MultilineCropPolicy())
        self.assertEqual(len(strips), 2)
        self.assertGreaterEqual(strips[0].size[1], 14)
        self.assertGreaterEqual(strips[1].size[1], 14)

        layout = PaddleWeightsLayout(Path("."), None, None, None, None, None, None)
        sess = PaddleOnnxSessions(layout)
        fake_outputs = [
            {
                "text": "12,34",
                "confidence": 0.90,
                "min_margin": 0.70,
                "mean_margin": 0.80,
                "mean_entropy": 0.10,
                "mixed_script": False,
                "timesteps": 10,
                "vocab_size": 100,
                "model_id": "eslav_pp_ocrv5_mobile_rec",
            },
            {
                "text": "56,78",
                "confidence": 0.80,
                "min_margin": 0.50,
                "mean_margin": 0.60,
                "mean_entropy": 0.30,
                "mixed_script": False,
                "timesteps": 12,
                "vocab_size": 100,
                "model_id": "eslav_pp_ocrv5_mobile_rec",
            },
        ]
        with patch.object(sess, "recognize_crop_fast", side_effect=fake_outputs):
            agg = sess.recognize_crop_multiline(img)
        self.assertEqual(agg["text"], "12,34 56,78")
        self.assertEqual(agg["line_count"], 2)
        self.assertAlmostEqual(agg["confidence"], 0.85, places=6)
        self.assertAlmostEqual(agg["min_margin"], 0.50, places=6)
        self.assertAlmostEqual(agg["mean_margin"], 0.70, places=6)
        self.assertAlmostEqual(agg["mean_entropy"], 0.20, places=6)
        self.assertEqual(agg["timesteps"], 22)


class MultiTaskCriticV2Tests(unittest.TestCase):
    def test_shape_heads_int8_guard_and_latency_budget(self) -> None:
        with self.assertRaisesRegex(ValueError, "static_int8_forbidden"):
            MultiTaskCellCriticV2Model(precision="int8")

        model = MultiTaskCellCriticV2Model(precision="fp32")
        crop = _make_crop(draw_line=True)
        resized, visual = preprocess_rgb_crop(crop)
        self.assertEqual(resized.size, (CRITIC_IMAGE_WIDTH, CRITIC_IMAGE_HEIGHT))
        self.assertEqual(resized.mode, "RGB")
        self.assertEqual(len(visual), 8)
        self.assertEqual(len(CRITIC_META_FEATURE_NAMES), 16)
        meta = extract_meta_features(crop, "12,34", "12.34", mixed_script=False)
        self.assertEqual(len(meta), 16)
        agree_idx = CRITIC_META_FEATURE_NAMES.index("candidates_agree")
        self.assertEqual(meta[agree_idx], 0.0)
        meta_norm = extract_meta_features(crop, "АБ  12", "аб 12", mixed_script=False)
        self.assertEqual(meta_norm[agree_idx], 1.0)

        pred = model.assert_latency_budget(crop, budget_ms=5.0)
        self.assertEqual(set(pred.defects.keys()), set(DEFECT_HEAD_NAMES))
        self.assertEqual(len(pred.defects), 8)
        self.assertTrue(0.0 <= pred.p_err <= 1.0)
        self.assertTrue(0.0 <= pred.p_ok_1 <= 1.0)
        self.assertTrue(0.0 <= pred.p_ok_2 <= 1.0)
        self.assertTrue(0.0 <= pred.p_y1_gt_y2 <= 1.0)

        # Bit-exact canonical serialization roundtrip.
        blob = model.to_canonical_bytes()
        restored = MultiTaskCellCriticV2Model.from_canonical_bytes(blob)
        self.assertEqual(model.sha256(), restored.sha256())

    def test_losses_temperature_calibration_auroc_and_ece(self) -> None:
        l_easy = focal_bce_loss(0.95, 1.0, gamma=2.0)
        l_hard = focal_bce_loss(0.20, 1.0, gamma=2.0)
        self.assertGreater(l_hard, l_easy * 10.0)
        mt = kendall_gal_cipolla_loss(0.5, 0.3, 0.2, [0.0, 0.1, -0.1])
        self.assertGreater(mt, 0.0)

        # Overconfident logits -> fitted temperature T_A > 1 improves calibration.
        logits = [-4.0, -3.5, -2.5, -2.0, -1.5, 1.5, 2.0, 2.5, 3.5, 4.0]
        labels = [0, 0, 0, 1, 0, 1, 0, 1, 1, 1]
        temp = fit_temperature_a(logits, labels)
        self.assertGreater(temp, 0.2)
        import math

        probs = [1.0 / (1.0 + math.exp(-z / temp)) for z in logits]
        self.assertGreaterEqual(compute_auroc(probs, labels), 0.85)
        self.assertLessEqual(compute_ece(probs, labels), 0.25)

    def test_critic_v2_engine_and_cascade_router(self) -> None:
        img = _make_crop()
        model = MultiTaskCellCriticV2Model(precision="fp32")
        reg = default_registry(critic_model=model)
        self.assertIsNotNone(reg.get("multitask_critic_v2"))
        eng = reg.require("multitask_critic_v2")
        res = eng.run(
            EngineRequest(
                "s" * 64,
                1,
                (0, 0, 100, 40),
                300,
                None,
                img,
                metadata={"readings": {"a": {"text": "12,34"}, "b": {"text": "12.34"}}},
            )
        )
        self.assertEqual(res.status, "OK")
        self.assertIn("defects", res.observations[0])
        self.assertIn("verifier", res.observations[0])
        self.assertIn("temperature_a", res.observations[0])

        recs = [
            {"kind": "region", "status": "OK", "gaps": []},
            {"kind": "word", "profile": "prepared", "text": "12,34", "confidence": "90"},
            {
                "kind": "cell",
                "rows": [0, 1],
                "columns": [0, 1],
                "box": [10, 10, 120, 35],
                "readings": {"prepared": {"words": [2], "text": "12,34"}},
            },
        ]
        rep = CascadeRouter().route_page(
            recs,
            page_image=img,
            policy=CascadePolicy(scheme=CascadeScheme.CPU_ONLY, threshold=0.85),
            registry=reg,
            address_base={"page": 1, "source_sha": "s" * 64},
        )
        self.assertEqual(len(rep.decisions), 1)

    def test_no_tempfile_in_worker_and_tess_profile(self) -> None:
        for rel in ("adapters/ocr/engines/worker.py", "adapters/ocr/engines/tess_profile.py"):
            src = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("import tempfile", src, rel)
            self.assertNotIn("tempfile.", src, rel)
            self.assertIn("from ops.scratch import Scratch", src, rel)

    def test_critic_metadata_propagates_word_conf_ctc_and_ignores_ocr_preview_noise(self) -> None:
        from unittest.mock import patch

        from adapters.ocr.cascade.cascade import _cell_critic_metadata
        from benchmarks.ocr import matrix as ocr_matrix

        cell = {
            "readings": {
                "prepared": {"text": "12,34", "words": [2]},
                "ocr": {"text": "GARBAGE", "words": [3]},
            }
        }
        meta = _cell_critic_metadata(cell, {2: 96.0, 3: 20.0})
        self.assertEqual(meta["word_confidences"], [0.96])
        self.assertGreater(meta["ctc_stats"]["min_margin"], 0.9)
        self.assertFalse(meta["mixed_script"])

        # Explicit CTC stats override synthesized proxy.
        cell_ctc = {
            "readings": {
                "prepared": {"text": "12,34", "words": [2]},
                "eslav": {
                    "text": "12,34",
                    "words": [],
                    "ctc_stats": {
                        "min_margin": 0.77,
                        "mean_margin": 0.88,
                        "mean_entropy": 0.12,
                        "mean_confidence": 0.91,
                    },
                },
            }
        }
        meta_ctc = _cell_critic_metadata(cell_ctc, {2: 50.0})
        self.assertEqual(meta_ctc["ctc_stats"]["min_margin"], 0.77)

        # MultiTaskCriticV2Engine skips low-DPI "ocr" preview noise when pairing (y1, y2).
        captured: list[tuple[str, str, dict | None]] = []

        class _SpyModel:
            def predict(self, _im, y1, y2, *, ctc_stats=None, mixed_script=False):
                del mixed_script
                captured.append((y1, y2, ctc_stats))
                return MultiTaskCellCriticV2Model().predict(_im, y1, y2, ctc_stats=ctc_stats)

        eng = MultiTaskCriticV2Engine(model=_SpyModel())
        res = eng.run(
            EngineRequest(
                "s" * 64,
                1,
                None,
                300,
                None,
                _make_crop(),
                metadata={"readings": cell["readings"], "word_confidences": [96.0]},
            )
        )
        self.assertEqual(res.status, "OK")
        self.assertEqual((captured[0][0], captured[0][1]), ("12,34", ""))
        self.assertIsNotNone(captured[0][2])

        # Matrix Pass 2 propagates majority 270° volume consensus to outlier page.
        seen_consensus: list[tuple[int, int | None]] = []

        def _fake_obs(args):
            pno = args[1]["page"]
            cons = args[6]
            seen_consensus.append((pno, cons))
            eff = 270 if (pno in (2, 3) or cons == 270) else 0
            return (
                pno,
                eff,
                {"page": pno, "width_mpt": 100.0, "height_mpt": 100.0, "rotation": 0, "blocks": []},
                1,
                1,
                [],
                0,
            )

        fake_docs = [{"code": "SYN-DOC", "file": "syn.pdf"}]
        fake_reqs = [{"page": p, "object": [p, 0], "rotate": 0, "images": []} for p in (1, 2, 3)]
        with (
            patch.object(ocr_matrix, "build_pdf_requests", return_value=fake_reqs),
            patch.object(ocr_matrix, "_observe_and_route_page", side_effect=_fake_obs),
        ):
            ocr_matrix._run_pdf_pages_flat(fake_docs, ROOT, tools_cfg_str="x", cw_str=None, threshold=0.8, workers=1)
        self.assertIn((1, 270), seen_consensus)


if __name__ == "__main__":
    unittest.main()
