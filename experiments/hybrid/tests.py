"""Small deterministic controls in addition to the Compose end-to-end pass."""
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import shutil
import time
import unittest
from ops.scratch import Scratch
from unittest.mock import patch

from adapters.providers.transports.hybrid import classify, VISIBLE
from adapters.wire import sha
from .trial import Approval, Denied, trial


def example():
    def observation(col, lexeme):
        state = "absent" if lexeme is None else "present"
        address = dict(space="trial", rev="r", snap="s", part="sheet1", ref="row1",
                       selector=dict(cell=col+"1"))
        cell = dict(cell=col+"1", type="n", formula=None, visibility=VISIBLE.copy(),
                    cache=dict(state=state, lexeme=lexeme), merge_origin=None, master_cell=None)
        return dict(address=address, profile="decimal",
                    value=dict(cell=cell, layer="grid", state=state, lexeme=lexeme))

    obs = {k+"1": observation(k, v) for k, v in zip("ABC", ("0", "7", None))}
    obs["C1"]["value"]["cell"]["formula"] = dict(source="A1*B1", attributes={})
    return dict(job="job", observations=obs, outcomes=[dict(item="C1", reason="absent",
                                                           proposal=None, verification=None)])


class Controls(unittest.TestCase):
    def setUp(self):
        temp = Scratch()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.d = classify(example(), {})
        self.grant = Approval(sha(self.d.record()), 1, int(time.time())+60, 2, "responses", True, True)
        self.deny = None
        self.actions = []

    @contextmanager
    def guard(self, action, decision):
        self.actions.append(action)
        if action == self.deny:
            raise Denied("blocked")
        yield 1

    def test_context(self):
        w = example()
        obs = w["observations"]
        obs["B1"]["address"]["snap"] = "elsewhere"
        with self.assertRaisesRegex(ValueError, "binding"):
            classify(w, {})
        obs["B1"]["address"]["snap"] = "s"
        obs["A1"]["value"]["cell"]["visibility"]["row"] = True
        self.assertEqual(classify(w, {}).cause, "hidden")
        del obs["A1"]
        self.assertEqual(classify(w, {}).cause, "context_mismatch")
        w = example()
        w["observations"]["A1"]["value"]["cell"]["formula"] = {"source": "F1"}
        self.assertEqual(classify(w, {}).cause, "operand_unavailable")

    def test_preflight_and_release(self):
        cases = [dict(channel="other"), dict(data=False), dict(spend=False), dict(epoch=2),
                 dict(evidence="other"), dict(expires=0), dict(budget=0), dict(data="yes")]
        with trial(self.root/"good", create=True) as good:
            good.process(self.d, self.grant, self.guard)
            self.assertEqual(good.issue(self.d, self.grant, self.guard)["value"], "0")
            self.assertEqual(self.actions, ["reserve", "arm", "call.armed", "issue"])
            for i, patch in enumerate(cases):
                grant = replace(self.grant, **patch)
                with self.subTest(patch=patch), trial(self.root/str(i), create=True) as session:
                    session.process(self.d, grant, self.guard)
                    self.assertEqual(session.issue(self.d, grant, self.guard)["state"], "refused")
                    self.assertIsNone(session.audit(self.d.key))
                    self.assertEqual(session.used(), 0)
                    with self.assertRaises(Denied):
                        good.issue(self.d, grant, self.guard)
            self.deny = "issue"
            with self.assertRaises(Denied):
                good.issue(self.d, self.grant, self.guard)

    def test_denial_after_reserve(self):
        for action in ("arm", "call.armed"):
            self.deny = action
            with trial(self.root/action, create=True) as session:
                session.process(self.d, self.grant, self.guard)
                self.assertEqual(session.issue(self.d, self.grant, self.guard)["state"], "refused")
                self.assertEqual(session.used(), 2)
                self.assertEqual(session.audit(self.d.key)["transport"], "revoked")
                self.assertEqual(list(session.journal.execute("SELECT * FROM calls")), [])

    def test_faults(self):
        for route in ("responses", "compatible"):
            grant = replace(self.grant, channel=route)
            for fault, reason in (("lost", "unknown"), ("context", "invalid"), ("model", "invalid"),
                                  ("truncated", "invalid"), ("abstain", "abstain")):
                path = self.root/(route+fault)
                with self.subTest(route=route, fault=fault), trial(path, create=True) as session:
                    session.process(self.d, grant, self.guard, fault=fault)
                    self.assertEqual(session.used(), 2)
                    result = session.issue(self.d, grant, self.guard)
                    self.assertEqual((result["state"], result["reason"]), ("gap", reason))
                with trial(path) as session:
                    session.process(self.d, self.grant, self.guard)
                    self.assertEqual(session.journal.execute("SELECT count(*) FROM calls").fetchone(), (1,))
                    session.settle(self.d.key)
                    session.settle(self.d.key)
                    self.assertEqual(session.used(), 1)

    def test_interruption_after_effect(self):
        path = self.root/"crash"
        with trial(path, create=True) as session:
            with patch.object(session.ledger, "close", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    session.process(self.d, self.grant, self.guard)
            self.assertEqual(session.used(), 2)
            self.assertEqual(session.journal.execute("SELECT count(*) FROM calls").fetchone(), (1,))
            with self.assertRaisesRegex(ValueError, "reconcile"):
                session.process(self.d, self.grant, self.guard)
        with self.assertRaisesRegex(ValueError, "reconcile"), trial(path):
            self.fail("uncertain commit")

    def test_rollback_and_owner(self):
        for file in ("ledger", "journal"):
            path = self.root/file
            with trial(path, create=True) as session:
                with self.assertRaises(BlockingIOError), trial(path):
                    self.fail("second owner")
                shutil.copyfile(path/file, self.root/"old")
                session.process(self.d, self.grant, self.guard)
            shutil.copyfile(self.root/"old", path/file)
            with self.assertRaisesRegex(ValueError, "reconcile"), trial(path):
                self.fail("stale backup")


if __name__ == "__main__":
    unittest.main()
