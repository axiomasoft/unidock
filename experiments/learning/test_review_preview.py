"""Independent PG boundary fixtures, no DB connection or training."""

import unittest
from copy import deepcopy

from adapters.wire import sha

from .review_preview import preview
from .synthetic import PROCESSORS


class ReviewPreview(unittest.TestCase):
    def setUp(self):
        raw = bytes([0, 153, 241] * 4)
        pixels = {
            "state": "pixels",
            "tile_sha": sha(b"tile"),
            "pixels_sha": sha(raw),
            "crop": [2, 1, 4, 3],
        }
        target = {
            "address": {
                "v": 1,
                "space": "s",
                "rev": "r",
                "snap": "snap",
                "part": "part",
                "ref": "ref",
                "selector": {"transform": sha("transform")},
            },
            "original_sha": sha("input"),
            "value": pixels,
        }
        self.event = {
            "v": 1,
            "source": "lab",
            "purpose": "general",
            "processor": PROCESSORS[0],
            "kind": "ocr",
            "author": "author",
            "reviewer": "reviewer",
            "review_sha": sha("review"),
            "method": sha("method"),
            "grant": {"id": "g", "expires": "2030-01-01T01:00:00+00:00"},
            "proposal": "-01,56 кг",
            "item": "t",
            "observation": {"inputs": {"t": target}},
            "pixels": dict(pixels, rgb=raw.hex()),
        }

    def check_batch(self, changes=None):
        def read(source, issue, purpose, processor):
            if self.event is None:
                return None
            value = dict(self.event, issue=issue)
            if changes and issue == "b":
                value.update(changes)
            return value

        return preview(read, "lab", PROCESSORS[0], ["a", "a", "b"], lambda: 1800000000)

    def test_digest_and_recheck(self):
        result = self.check_batch()
        self.assertEqual(
            (result["issues"], result["unique"], result["exported"]), (2, 1, 0)
        )
        self.assertEqual(self.check_batch(), result)
        self.event["observation"]["inputs"]["note"] = {"address": "other"}
        self.assertNotEqual(self.check_batch(), result)
        self.event = None
        with self.assertRaisesRegex(ValueError, "scope"):
            self.check_batch()

    def test_invalid(self):
        for changed in (
            {"processor": "ocr"},
            {"purpose": "agelto"},
            {"source": "other"},
            {"kind": "consumer"},
            {"reviewer": "author"},
            {"proposal": "different"},
            {"proposal": "two\nlines"},
            {"grant": {"id": "old", "expires": "2020-01-01T00:00:00+00:00"}},
        ):
            with self.assertRaises(ValueError):
                self.check_batch(changed)
        pixels = deepcopy(self.event["pixels"])
        pixels["rgb"] = "ee" * 12
        with self.assertRaisesRegex(ValueError, "crop"):
            self.check_batch({"pixels": pixels})
        pixels["crop"][2] += 1
        with self.assertRaisesRegex(ValueError, "observation"):
            self.check_batch({"pixels": pixels})
