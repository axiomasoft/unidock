"""Offline faults. All mutations affect private copies only."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import runpy
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from adapters.wire import sha
from ops.ocr import method
from ops.ocr.synthetic import REGIONS, fixture
from ops.ocr.trial import Trial
from worker import STATS


class Controls(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        data, self.png = fixture()
        self.source = dict(png=sha(self.png), original=sha(data),
                           cell=dict(space="trial", rev="r", snap="s", part="sheet1",
                                     ref="row1", v=1, selector={"cell": "A1"}))

        @contextmanager
        def access(binding, source):
            self.assertEqual((binding, source), ("local", self.source))
            yield self.png

        self.trial = Trial(self.root/"ledger", self.root/"cache", access, create=True)
        self.end = int(time.time()) + 600
        self.job = self.activate(["e05"])
        self.assertIn("epoch", self.job)

    def activate(self, names, rects=REGIONS[:1]):
        return self.trial.activate("local", self.source, self.png, rects, names, self.end)

    def gap(self, status, reason):
        self.assertEqual(status, dict(state="gap", reason=reason))

    def store(self):
        self.assertEqual(self.trial.request(self.job, run=True)["state"], "stored")

    def test_conflict_limits_and_unknown(self):
        before = len(STATS)
        self.gap(self.activate(["e05", "best"]), "profile_conflict")
        self.gap(self.activate(["latest"]), "version_unavailable")
        self.gap(self.activate(["best"], [[-1, 0, 40, 40]]), "region")
        self.gap(self.activate(["best"], [[0, 0, 500, 300]]), "pixel_limit")
        self.gap(self.activate(["best"], REGIONS*2), "region_limit")
        self.gap(self.activate(["best"], REGIONS[:1]*2), "duplicate_region")
        self.assertEqual(len(STATS), before)
        with self.trial.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM gaps").fetchone()[0], 6)

    def test_scope_and_expiry(self):
        self.store()
        for key, value, reason in [("layers", ["text"], "scope"), ("training", True, "scope"),
                                    ("binding", "host", "stale_grant"), ("targets", [], "stale_grant")]:
            job = deepcopy(self.job)
            job["grant"][key] = value
            self.gap(self.trial.request(job), reason)
        job = deepcopy(self.job)
        job["grant"]["method"]["language"] = "eng"
        self.gap(self.trial.request(job), "profile_changed")
        with patch("time.time", return_value=self.end):
            self.gap(self.trial.request(self.job, run=True), "expired")
            self.gap(self.trial.request(self.job), "expired")

    def test_bundle_and_compatibility(self):
        spec = self.job["grant"]["method"]
        with method.stage(spec) as folder:
            self.assertEqual({str(f.relative_to(folder)) for f in folder.rglob("*") if f.is_file()},
                             {"tesseract", "lang/configs/tsv", "lang/rus.traineddata",
                              "libtesseract.so.5", "liblept.so.5"})
        for key in ("handler", "dpi", "language", "schema", "placement", "operation", "input"):
            with self.assertRaisesRegex(ValueError, "incompatible_method"):
                method.bundle_files(dict(spec, **{key: "unknown"}))

    def test_missing_and_replaced(self):
        self.store()
        before = len(STATS)
        path = self.root/"weights"
        profile = method.select("e05")
        model = replace(profile.model("rus"), path=path)
        with patch.object(method, "select", return_value=replace(profile, models=(model, profile.model("eng")))):
            self.gap(self.trial.request(self.job), "weights_unavailable")
            path.write_bytes(b"changed")
            self.gap(self.trial.request(dict(self.job, repeat=1), run=True), "weights_changed")
            self.gap(self.trial.request(self.job), "weights_changed")
        with patch.object(method, "TSV", path):
            self.gap(self.trial.request(self.job), "config_changed")
        with patch.dict(method.RUNTIME, tesseract=(path, method.RUNTIME["tesseract"][1])):
            self.gap(self.trial.request(self.job), "runtime_changed")
        self.assertEqual(len(STATS), before)

    def test_revoke_before_commit(self):
        def revoke(_):
            self.trial.revoke(self.job)
        self.gap(self.trial.request(self.job, run=True, after_crop=revoke), "profile_revoked")
        self.gap(self.activate(["e05"]), "profile_revoked")
        self.assertEqual(list(self.trial.cache.iterdir()), [])

    def test_switch_during_work(self):
        def switch(_):
            self.assertGreater(self.activate(["best"])["epoch"], self.job["epoch"])
        self.gap(self.trial.request(self.job, run=True, after_crop=switch), "stale_grant")
        self.assertEqual(list(self.trial.cache.iterdir()), [])
        restored = self.activate(["e05"])
        self.assertEqual(restored["grant"], self.job["grant"])
        self.assertGreater(restored["epoch"], self.job["epoch"])
        self.gap(self.trial.request(self.job), "stale_grant")

    def test_unavailable_method_after_worker(self):
        config = self.root / "tsv"
        config.write_bytes(method.TSV.read_bytes())

        def change(_):
            config.write_bytes(b"modified")
        with patch.object(method, "TSV", config):
            self.gap(self.trial.request(self.job, run=True, after_crop=change), "config_changed")
        self.assertEqual(list(self.trial.cache.iterdir()), [])

    def test_restored_or_damaged(self):
        self.store()
        before = len(STATS)
        self.store()
        self.assertEqual(before, len(STATS))
        file, = self.trial.cache.iterdir()
        result = file/"result.json"
        result.chmod(0o600)
        result.write_bytes(b"changed")
        self.gap(self.trial.request(self.job), "result_changed")
        self.trial.ledger = self.root/"missing"
        self.gap(self.trial.request(self.job), "policy_unavailable")


class Evidence(unittest.TestCase):
    def test_tampered_scores(self):
        sys.path.insert(0, str(method.ROOT / "ops"))
        try:
            checker = runpy.run_path(str(method.ROOT / "ops/check-ocr.py"))
        finally:
            sys.path.pop(0)
        record = json.loads((checker["OUT"] / "ocr.json").read_bytes())
        checker["verify"](record)
        for key in ("confirmed", "rev", "value", "matrix", "missing", "epoch"):
            with self.subTest(key=key):
                altered = deepcopy(record)
                profile = altered["profiles"][1]
                row = profile["rows"][0]
                if key == "confirmed":
                    row["confirmed"] = True
                elif key == "rev":
                    row["address"]["rev"] = record["profiles"][0]["cell"]["rev"]
                elif key == "value":
                    row["value"] = "0"
                elif key == "matrix":
                    row["target"]["transform"]["page_to_crop"][4] += 1
                elif key == "missing":
                    profile["rows"].pop()
                else:
                    altered["rollback_epochs"][-1] = 1
                profile["result_sha"] = sha(dict(state="review", job=profile["job"], rows=profile["rows"]))
                with self.assertRaises(ValueError):
                    checker["verify"](altered)


if __name__ == "__main__":
    unittest.main()
