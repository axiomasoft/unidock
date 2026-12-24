"""Small controls for registration, family partitions and handling ambiguous evidence."""

import tempfile
import unittest
from pathlib import Path

from adapters.wire import sha
from tools.learning.registry import Registry
from tools.learning.selection import partition
from tools.learning.store import publish

from .benchmark import flag, inspect, overlap, score


class Safety(unittest.TestCase):
    def test_artifacts(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            files = {"weights": b"abc"}
            for key in ("..", "x/y", "/tmp"):
                with self.assertRaises(ValueError):
                    publish(root, key, files)
            with self.assertRaises(InterruptedError):
                publish(root, "v1", files, interrupt=True)
            self.assertEqual(list(root.iterdir()), [])
            folder = publish(root, "v1", files)
            self.assertEqual(publish(root, "v1", files), folder)
            with self.assertRaises(ValueError):
                publish(root, "v1", {"weights": b"xyz"})
            self.assertEqual((folder / "weights").read_bytes(), b"abc")

    def test_contract_before_weights(self):
        with tempfile.TemporaryDirectory() as d:
            registry = Registry(Path(d), None, {})
            address = {"rev": "a"}
            limits = {
                "allow": [sha(address)],
                "online": True,
                "placement": "local",
                "cpu_ms": 10,
                "memory_mib": 256,
                "usd8": 0,
            }
            contract = {
                "operation": "read",
                "schema": 1,
                "input": "RGB8",
                "output": "lexeme",
                "cpu_ms": 10,
                "memory_mib": 256,
                "usd8": 0,
                "gpu": False,
            }

            def profile(**overrides):
                v = registry.register(
                    "test",
                    "digits",
                    {"reader": b"abc"},
                    dict(contract, **overrides),
                    "test",
                    "synthetic",
                    "fixture",
                )
                return {("operation", "read"): v}

            def select(policy):
                return registry.choose(policy, "read", address, limits)

            with self.assertRaisesRegex(ValueError, "incompatible operation"):
                select(profile(output="probability"))
            for changes in (
                {"gpu": True},
                {"usd8": None},
                {"usd8": 1},
                {"cpu_ms": -1},
                {"memory_mib": 257},
            ):
                with self.assertRaisesRegex(ValueError, "limit"):
                    select(profile(**changes))
            policy = profile()
            decision, files = select(policy)
            self.assertEqual(decision["address"], address)
            files["reader"].unlink()
            limits["memory_mib"] = 1
            with self.assertRaisesRegex(ValueError, "limit"):
                select(policy)

    def test_family(self):
        a = {"family": "A", "split": "train", "cohort": "synthetic"}
        for b in (
            dict(a, split="probe"),
            dict(a, cohort="regression"),
            dict(a, cohort="evaluation"),
        ):
            with self.assertRaisesRegex(ValueError, "overlap"):
                partition({"one": a, "two": b})

    def test_shared_missing(self):
        for answers in ({}, {"a": None}):
            self.assertEqual(score({"a": None}, answers, {"a": False})["whole"], 0)
        self.assertEqual(score({"a": None}, {"a": None}, {"a": True})["abstained"], 1)

    def test_dispute(self):
        self.assertIsNone(inspect("09", flag(0.96)))
        self.assertIsNone(inspect("0,9", flag(0.55)))
        self.assertEqual(inspect("0,9", flag(0.8)), "0,9")
        self.assertEqual(overlap([0, 0, 10, 10], [0, 0, 5, 10]), 0.5)
        counts = score(
            {"a": "7", "b": None, "c": "0"},
            {"a": "7", "b": "8"},
            {"a": False, "b": True, "c": True},
        )
        self.assertEqual(
            (counts["wrong"], counts["unsafe"], counts["gap"], counts["whole"]),
            (1, 1, 1, 0),
        )
