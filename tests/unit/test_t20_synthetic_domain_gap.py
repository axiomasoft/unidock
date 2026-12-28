"""Neutral unit tests for SyntheticDegradationPolicy determinism and spatial realism."""

from __future__ import annotations

import hashlib
import unittest

from tools.learning.domain_gap import extract_visual_embedding
from tools.learning.synthetic import SyntheticCellGenerator, SyntheticDegradationPolicy


class TestSyntheticDegradationPolicy(unittest.TestCase):
    def test_determinism_and_image_size_invariant(self) -> None:
        pol = SyntheticDegradationPolicy()
        s1 = SyntheticCellGenerator(seed=20261224, policy=pol).generate(8)
        s2 = SyntheticCellGenerator(seed=20261224, policy=pol).generate(8)
        self.assertEqual(len(s1), 8)
        for a, b in zip(s1, s2, strict=False):
            self.assertEqual(a.cohort, "synthetic")
            self.assertEqual(a.image.size, (192, 48))
            self.assertEqual(a.text, b.text)
            self.assertEqual(
                hashlib.sha256(a.image.tobytes()).hexdigest(),
                hashlib.sha256(b.image.tobytes()).hexdigest(),
            )

    def test_spatial_diversity_and_gradient_across_right_tiles(self) -> None:
        samples = SyntheticCellGenerator(seed=20261224).generate(40)
        embs = [extract_visual_embedding(s.image)[0] for s in samples]
        # Tiles t2 (idx 8..11) and t3 (idx 12..15) must carry non-trivial ink/gradient variance.
        t3_grads = [v[15] for v in embs]
        t7_grads = [v[31] for v in embs]
        t2_r = [v[8] for v in embs]
        self.assertGreater(sum(t3_grads) / len(t3_grads), 0.015)
        self.assertGreater(sum(t7_grads) / len(t7_grads), 0.015)
        mean_r = sum(t2_r) / len(t2_r)
        self.assertTrue(0.70 <= mean_r <= 0.94, f"unexpected t2 mean R={mean_r:.4f}")


if __name__ == "__main__":
    unittest.main()
