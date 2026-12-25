"""Negative controls for the published synthetic transcript, without Docker."""

import json
import unittest
from copy import deepcopy

from tests.shadow.evidence import ROOT, command, inventory, request, verify


class Shadow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = ROOT / "target/reports/shadow.json"
        if path.is_file():
            cls.report = json.loads(path.read_bytes())
            verify(cls.report)
        else:
            cls.report = None

    def reject(self, changes):
        if self.report is None:
            self.skipTest("no local shadow report in target/reports/shadow.json")
        for path, value in changes:
            with self.subTest(path=path):
                data = deepcopy(self.report)
                item = data
                for key in path[:-1]:
                    item = item[key]
                item[path[-1]] = value
                with self.assertRaises(ValueError):
                    verify(data)

    def test_host(self):
        self.assertEqual(command("left")["sha"], command("right")["sha"])
        self.assertNotEqual(request("left"), request("right"))
        with self.assertRaisesRegex(ValueError, "version unavailable"):
            command("missing")
        self.reject(
            [
                (("inventory", "missing", "sha"), inventory()["left"]["sha"]),
                (("inventory", "right", "origin"), inventory()["left"]["origin"]),
                (("imports", 1, "missing"), {}),
                (("imports", 0, "replays"), 1),
                (("imports", 1, "rows", "left", "request_sha"), request("right")),
            ]
        )

    def test_read(self):
        if self.report is None:
            self.skipTest("no local shadow report in target/reports/shadow.json")
        self.reject(
            [
                (("imports", 1, "rows", "left", "address", "selector", "cell"), "A2"),
                (("imports", 1, "rows", "left", "receipt_sha"), "0" * 64),
                (("restored", "right", "observation"), "0" * 64),
                (("returned", "delta", "value"), "600"),
                (("denied",), ["page"]),
                (("returned", "left"), self.report["imports"][0]["rows"]["left"]),
            ]
        )

    def test_return(self):
        if self.report is None:
            self.skipTest("no local shadow report in target/reports/shadow.json")
        self.reject(
            [
                (("cuts", 2, "writer"), 2),
                (("cuts", 2, "position"), self.report["cuts"][1]["position"]),
                (("cuts", 1, "delivery_sha"), "0" * 64),
                (("cuts", 2, "effects", "beta"), 5),
                (("copies", 1, "opening", "originals"), "0" * 64),
                (("copies", 1, "manifest", "sums", "data"), "0" * 64),
                (("witness", 2, "prev_sha"), "0" * 64),
                (("witness", 3, "key"), self.report["projects"][0]),
                (("blocked",), ["lag"]),
                (("retry", "duplicate_effects"), 1),
                (("release",), True),
                (("d15", "arbitrations"), 1),
            ]
        )


if __name__ == "__main__":
    unittest.main()
