"""Unit tests for Paddle ONNX vocab profiling, CTC script policy, DBNet localization, and dual-voice consensus."""

from __future__ import annotations

import unittest

from PIL import Image

from adapters.ocr.engines.paddle_onnx import (
    CropLocalizationPolicy,
    CtcScriptPolicy,
    DualVoiceConsensusPolicy,
    evaluate_dual_voice_consensus,
)
from adapters.ocr.engines.paddle_preprocess import (
    candidate_orientations,
    filter_and_order_det_boxes,
    prepare_rec_tensor,
)
from adapters.ocr.engines.paddle_vocab import (
    build_vocab_mask,
    decode_probs_fast,
    inspect_vocab_scripts,
)


def _has_numpy_and_cv2() -> bool:
    try:
        import cv2  # noqa: F401
        import numpy  # noqa: F401

        return True
    except Exception:
        return False


class PaddleLocalizationAndConsensusTests(unittest.TestCase):
    def test_inspect_vocab_scripts_distinguishes_cyrillic_and_cjk_only(self) -> None:
        eslav_like = ("", "0", "1", "А", "Б", "а", "б", "A", "Z", " ")
        prof_eslav = inspect_vocab_scripts(eslav_like)
        self.assertTrue(prof_eslav.has_cyrillic)
        self.assertTrue(prof_eslav.has_latin)
        self.assertTrue(prof_eslav.has_digits)
        self.assertFalse(prof_eslav.has_cjk)

        cjk_like = ("", "0", "1", "A", "中", "文", " ")
        prof_cjk = inspect_vocab_scripts(cjk_like)
        self.assertFalse(prof_cjk.has_cyrillic)
        self.assertTrue(prof_cjk.has_latin)
        self.assertTrue(prof_cjk.has_cjk)

    def test_candidate_orientations_probes_rotated_only_for_tall_narrow_strips(self) -> None:
        pol = CropLocalizationPolicy()
        wide = Image.new("RGB", (200, 40), (255, 255, 255))
        self.assertEqual([deg for deg, _ in candidate_orientations(wide, pol)], [0])

        tall = Image.new("RGB", (24, 160), (255, 255, 255))
        self.assertEqual([deg for deg, _ in candidate_orientations(tall, pol)], [90, 270, 0])

    def test_filter_and_order_det_boxes_drops_noise_and_orders_reading_rows(self) -> None:
        pol = CropLocalizationPolicy(
            min_box_height_ratio=0.35, min_box_width_px=8, min_box_height_px=8, box_expand_px=2
        )
        raw = [
            (120, 44, 190, 68),  # row 1 right
            (2, 4, 8, 8),  # tiny noise
            (10, 42, 90, 66),  # row 1 left
            (12, 8, 80, 30),  # row 0
        ]
        ordered = filter_and_order_det_boxes(raw, 200, 100, pol)
        self.assertEqual(
            ordered,
            [
                (10, 6, 82, 32),
                (8, 40, 92, 68),
                (118, 42, 192, 70),
            ],
        )

    def test_dual_voice_consensus_policy_strict_exact_decimal_and_fail_closed(self) -> None:
        pol = DualVoiceConsensusPolicy(min_paddle_confidence=0.80, min_paddle_margin=0.05)

        exact_ok = evaluate_dual_voice_consensus(
            "Итого",
            {"text": "Итого", "confidence": 0.92, "min_margin": 0.40, "mixed_script": False},
            pol,
        )
        self.assertTrue(exact_ok.agreed)
        self.assertEqual(exact_ok.match_kind, "exact")

        dec_ok = evaluate_dual_voice_consensus(
            "1 175,74",
            {"text": "1175,74", "confidence": 0.97, "min_margin": 0.21, "mixed_script": False},
            pol,
        )
        self.assertTrue(dec_ok.agreed)
        self.assertEqual(dec_ok.match_kind, "decimal")
        self.assertEqual(dec_ok.value, "1175.74")

        # Fail-closed on mixed_script, empty, low confidence, low margin, and disagreement.
        self.assertFalse(
            evaluate_dual_voice_consensus(
                "ТОМ",
                {"text": "ТОМ", "confidence": 0.99, "min_margin": 0.90, "mixed_script": True},
                pol,
            ).agreed
        )
        self.assertFalse(
            evaluate_dual_voice_consensus(
                "",
                {"text": "", "confidence": 0.99, "min_margin": 0.90, "mixed_script": False},
                pol,
            ).agreed
        )
        self.assertFalse(
            evaluate_dual_voice_consensus(
                "436",
                {"text": "436", "confidence": 0.88, "min_margin": 0.04, "mixed_script": False},
                pol,
            ).agreed
        )
        self.assertFalse(
            evaluate_dual_voice_consensus(
                "12,34",
                {"text": "12,35", "confidence": 0.99, "min_margin": 0.90, "mixed_script": False},
                pol,
            ).agreed
        )

    @unittest.skipUnless(_has_numpy_and_cv2(), "requires numpy and cv2")
    def test_prepare_rec_tensor_right_pads_narrow_crops_instead_of_stretching(self) -> None:
        import numpy as np

        narrow = Image.new("RGB", (10, 48), (0, 0, 0))
        tensor = prepare_rec_tensor(narrow, rec_height=48, rec_max_width=1600, rec_min_width=48)
        self.assertEqual(tensor.shape, (1, 3, 48, 48))
        # Left strip is black (-1.0), right padded region is white (+1.0).
        self.assertLess(float(np.mean(tensor[0, :, :, :10])), -0.95)
        self.assertGreater(float(np.mean(tensor[0, :, :, 12:])), 0.95)

    @unittest.skipUnless(_has_numpy_and_cv2(), "requires numpy and cv2")
    def test_ctc_script_policy_suppresses_greek_and_preserves_dominant_script(self) -> None:
        import numpy as np

        vocab = ("", "Ο", "О", "А", "A", " ")  # U+039F Greek Omicron vs U+041E Cyrillic O
        mask = build_vocab_mask(vocab, CtcScriptPolicy())
        self.assertFalse(bool(mask[1]))  # Greek excluded via Unicode name prefix
        self.assertTrue(bool(mask[2]))  # Cyrillic kept
        self.assertTrue(bool(mask[4]))  # Latin kept

        probs = np.array(
            [
                [0.01, 0.60, 0.35, 0.02, 0.01, 0.01],  # Greek slightly higher, Cyrillic second
                [0.01, 0.01, 0.01, 0.90, 0.06, 0.01],  # Cyrillic A
            ],
            dtype=np.float32,
        )
        out = decode_probs_fast(probs, vocab, script_policy=CtcScriptPolicy())
        self.assertEqual(out["text"], "ОА")
        self.assertFalse(out["mixed_script"])


if __name__ == "__main__":
    unittest.main()
