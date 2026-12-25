"""Offline adversarial controls against both process transports."""
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import time
import unittest

from adapters.providers.transports.direct import Settings
from adapters.providers.transports.hybrid import classify
from adapters.wire import sha
from ops.scratch import Scratch
from tests.integration.providers import marker

from .tests import example
from .trial import Approval, Denied, record, trial


def grant(d, route):
    return Approval(sha(record(d)), 1, int(time.time())+60, 1, route, True, True)


class DirectControls(unittest.TestCase):
    def setUp(self):
        work = Scratch()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.epoch = 1
        self.d = classify(example(), {})
        self.image = replace(self.d, packet=replace(self.d.packet, png=marker(17)))

    @contextmanager
    def guard(self, action, decision):
        yield self.epoch

    def test_preflight(self):
        d = self.d
        granted = grant(d, "codex")
        extra = replace(d, packet=replace(d.packet, text=d.packet.text+" extra"))
        hidden = replace(d, packet=replace(d.packet, png=marker(17)+b"extra"))
        cases = [
            (Settings(codex=True), hidden, grant(hidden, "codex"), "scope"),
            (Settings(codex=True), d, replace(granted, token_limit=8192), "unmetered"),
            (Settings(codex=True), d, replace(granted, usd8_limit=0), "unmetered"),
            (Settings(), d, granted, "disabled"),
            (Settings(agy=True), d, granted, "disabled"),
            (Settings(codex=True), d, grant(d, "agy"), "disabled"),
            (Settings(codex=True), d, grant(d, "hub-codex"), "unsupported"),
            (Settings(codex=True), d, None, "no_grant"),
            (Settings(codex=True), d, replace(granted, budget=0), "budget"),
            (Settings(codex=True), d, replace(granted, spend=False), "permission"),
            (Settings(codex=True), d, replace(granted, data=False), "permission"),
            (Settings(codex=True), extra, grant(extra, "codex"), "scope"),
            (Settings(codex=True), self.image, granted, "scope"),
            (Settings(codex=True, timeout_ms=0), d, granted, "timeout_limit"),
        ]
        for n, (settings, decision, g, reason) in enumerate(cases):
            with self.subTest(n=n), trial(self.root/str(n), create=True, direct=settings) as s:
                s.process(decision, g, self.guard)
                self.assertEqual(s.issue(decision, g, self.guard)["reason"], reason)
                self.assertEqual(s.used(), 0)
                self.assertEqual(list(s.journal.execute("SELECT * FROM calls")), [])

    def test_image_and_revocation(self):
        d = self.image
        for route in ("codex", "agy"):
            self.epoch = 1
            g = grant(d, route)
            with trial(self.root/route, create=True, direct=Settings(**{route: True})) as s:
                s.process(d, g, self.guard)
                result = s.issue(d, g, self.guard)
                self.assertEqual(result["value"], "0")
                self.assertFalse(result["confirmed"])
                self.assertEqual(result["address"], d.evidence["observations"]["C1"]["address"])
                self.assertEqual(s.audit(d.key)["unit"], "launch")
                self.assertEqual(s.db.execute("SELECT image_sha FROM observations").fetchone(),
                                 (sha(d.packet.png),))
                with self.assertRaisesRegex(ValueError, "conflict"):
                    s.process(self.d, grant(self.d, route), self.guard)
                self.epoch = 2
                with self.assertRaises(Denied):
                    s.issue(d, g, self.guard)
            with self.assertRaisesRegex(ValueError, "mixed budgets"), trial(self.root/route):
                self.fail("subscription and USD-8 share a ledger")

    def test_loss_invalid_reply_and_reopen(self):
        d = self.image
        for route, other in (("agy", "codex"), ("codex", "agy")):
            g = grant(d, route)
            faults = dict(lost="unknown", timeout="timeout", address="invalid",
                          identity="invalid", layer="invalid", range="invalid", large="unknown",
                          model="invalid", revision="invalid", retry="invalid", wrong="arithmetic")
            if route == "codex":
                faults.update(early="invalid", symlink="invalid")
            else:
                faults.update(discrepancy="invalid")
            for fault, reason in faults.items():
                root = self.root/(route+fault)
                settings = Settings(True, True, 300 if fault == "timeout" else 1500)
                with self.subTest(route=route, fault=fault), trial(root, create=True, direct=settings) as s:
                    s.process(d, g, self.guard, fault=fault)
                    result = s.issue(d, g, self.guard)
                    self.assertEqual((result["state"], result["reason"]), ("gap", reason))
                    self.assertIsNone(s.audit(d.key)["paid"])
                    self.assertEqual(s.used(), 1)
                with trial(root, direct=settings) as s:
                    s.process(d, grant(d, other), self.guard)
                    self.assertEqual(s.journal.execute("SELECT count(*) FROM calls").fetchone(), (1,))
                    s.settle(d.key)
                    s.settle(d.key)
                    self.assertEqual(s.used(), 1)
                    self.assertEqual(s.issue(d, g, self.guard)["reason"], reason)


if __name__ == "__main__":
    unittest.main()
