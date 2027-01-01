"""Unit tests for Exact Unlearning by family_id, SISA, Holm–Bonferroni gate, and Scratch store."""

from __future__ import annotations

import unittest
from pathlib import Path

from adapters.wire import sha
from ops.scratch import Scratch
from tools.learning.amendments import FileJournal
from tools.learning.offload import (
    PROTECTED_ERROR_CLASSES,
    ClassEvalSample,
    OffloadRolloutManager,
    canary_bucket,
    holm_bonferroni_gate,
)
from tools.learning.registry import Registry
from tools.learning.selection import Authority
from tools.learning.unlearning import (
    FORBIDDEN_APPROXIMATE_METHODS,
    ExactUnlearningExecutor,
    SisaPartitioner,
    reject_approximate_unlearning,
    select_unlearning_strategy,
)

ROOT = Path(__file__).resolve().parents[2]


def _make_multi_issue_family_fixture(root: Path):
    originals = root / "originals"
    orig_bytes = b"\x89PNG\r\n\x1a\norig-fam"
    orig_sha = sha(orig_bytes)
    (originals / orig_sha).mkdir(parents=True)
    (originals / orig_sha / "page.png").write_bytes(orig_bytes)

    crop_bytes = b"\x89PNG\r\n\x1a\ncrop-fam"
    crop_sha = sha(crop_bytes)
    basis_item = {"original": orig_sha, "crop_sha": crop_sha, "box": [0, 0, 192, 48]}

    records = {}
    permissions = {}
    now = 1_700_000_000.0
    grant_keys = {}
    for idx, fam in ((1, "fam_target"), (2, "fam_target"), (3, "fam_clean")):
        issue = f"iss_{idx}"
        rec = {
            "purpose": "general",
            "family": fam,
            "split": "train",
            "state": "fixed",
            "author": "alice",
            "reviewer": "bob",
            "target": basis_item,
            "basis": [basis_item],
            "label": f"{idx},00",
            "verifier_kind": "dual",
        }
        rec["proof"] = sha([rec["reviewer"], rec["target"], rec["basis"], rec["label"]])
        gk = sha([issue, "general", "multitask-critic-v2"])
        records[issue] = rec
        grant_keys[issue] = gk
        permissions[gk] = {
            "grant_id": f"g-{idx}",
            "record": sha(rec),
            "scope": [issue, "general", "multitask-critic-v2"],
            "issuer": "admin",
            "expires": now + 3600.0,
        }
    origins = {
        orig_sha: {
            "cohort": "development",
            "family": "fam_target",
            "split": "train",
            "address": sha(basis_item),
        }
    }
    journal = FileJournal(root / "journal.jsonl")
    auth = Authority(records, permissions, origins, journal, originals, clock=lambda: now)
    # Use distinct origin for fam_clean to satisfy strict family isolation.
    orig2 = b"\x89PNG\r\n\x1a\norig-clean"
    orig2_sha = sha(orig2)
    (originals / orig2_sha).mkdir(parents=True)
    (originals / orig2_sha / "page.png").write_bytes(orig2)
    basis2 = {"original": orig2_sha, "crop_sha": crop_sha, "box": [0, 0, 192, 48]}
    records["iss_3"]["target"] = basis2
    records["iss_3"]["basis"] = [basis2]
    records["iss_3"]["proof"] = sha(["bob", basis2, [basis2], "3,00"])
    permissions[grant_keys["iss_3"]]["record"] = sha(records["iss_3"])
    origins[orig2_sha] = {
        "cohort": "development",
        "family": "fam_clean",
        "split": "train",
        "address": sha(basis2),
    }
    return auth, journal, originals, grant_keys, lambda _b: crop_bytes


def _critic_contract(gpu: bool = False) -> dict:
    return {
        "operation": "critic_v2",
        "input": "RGB8",
        "schema": 1,
        "output": "critic_v2",
        "memory_mib": 128,
        "cpu_ms": 5,
        "usd8": 0,
        "gpu": gpu,
    }


class ExactUnlearningTests(unittest.TestCase):
    def test_rejects_approximate_unlearning_and_selects_strategies(self) -> None:
        for method in FORBIDDEN_APPROXIMATE_METHODS:
            with self.assertRaisesRegex(ValueError, "approximate_unlearning_forbidden"):
                reject_approximate_unlearning(method)
        self.assertEqual(select_unlearning_strategy(1000, is_tenant_lora=True), "tenant_lora")
        self.assertEqual(select_unlearning_strategy(3000), "retrain_from_v0")
        self.assertEqual(select_unlearning_strategy(25000, sisa_shards=8), "sisa")

    def test_sisa_family_isolation_and_retrain_fraction(self) -> None:
        sisa = SisaPartitioner(num_shards=4, num_slices=4)
        rows = [{"family_id": f"fam_{i // 5}", "id": i} for i in range(100)]
        sisa.add_rows(rows)
        plan = sisa.plan_unlearning("fam_0")
        self.assertEqual(plan.total_slices, 16)
        self.assertEqual(plan.surviving_rows, 95)
        self.assertTrue(0.06 <= plan.retrain_fraction <= 0.25)
        self.assertAlmostEqual(sisa.expected_retrain_fraction(), 0.15625)

    def test_exact_unlearning_family_dag_epoch_d13_keep_and_sla(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            auth, journal, originals, grant_keys, resolve = _make_multi_issue_family_fixture(root)
            ds_dir, _ = auth.export(root / "datasets", "general", "multitask-critic-v2", resolve)
            reg = Registry(root / "models", auth, {ds_dir.name: ds_dir})
            v0 = reg.register(
                "multitask-critic", "critic_v2", {"w": b"v0"}, _critic_contract(), "v0", "Apache-2.0", "base"
            )
            v1 = reg.register(
                "multitask-critic",
                "critic_v2",
                {"w": b"v1"},
                _critic_contract(),
                "v1",
                "Apache-2.0",
                "dev",
                parents=(v0,),
                run={"dataset": ds_dir.name, "processor": "multitask-critic-v2"},
            )
            v2 = reg.register(
                "multitask-critic",
                "critic_v2",
                {"w": b"v2"},
                _critic_contract(),
                "v2",
                "Apache-2.0",
                "dev",
                parents=(v1,),
            )
            cache = root / "staging_cache"
            cache.mkdir()
            (cache / "evidence.png").write_bytes(b"derived")

            executor = ExactUnlearningExecutor(
                registry=reg,
                journal=journal,
                originals_dir=originals,
                derived_caches=(cache,),
            )
            catalog = {"v0": v0, "v1": v1, "v2": v2}
            rep = executor.execute_revocation(
                grant_or_family=grant_keys["iss_1"],
                catalog=catalog,
                catalog_epoch=7,
            )
            self.assertTrue(rep.sla_passed)
            self.assertLessEqual(rep.elapsed_s, 5.0)
            self.assertEqual(rep.catalog_epoch, 8)
            self.assertEqual(rep.disabled_versions, ("v1", "v2"))
            self.assertEqual(rep.rolled_back_to["v2"], v0.version)
            self.assertFalse(cache.exists())
            self.assertTrue(originals.exists())
            # Sibling issue in same family_id is also blocked from eligible_amendment!
            self.assertIn("fam_target", auth.revoked_families())
            with self.assertRaisesRegex(ValueError, "expired or revoked"):
                auth.check("iss_2", "general", "multitask-critic-v2", auth.revoked())

            # D13 guard refuses to purge originals_dir.
            bad_exec = ExactUnlearningExecutor(
                registry=reg,
                journal=journal,
                originals_dir=originals,
                derived_caches=(originals,),
            )
            with self.assertRaisesRegex(ValueError, "d13_keep_violation"):
                bad_exec.execute_revocation(grant_or_family="fam_clean", catalog=catalog, catalog_epoch=8)

    def test_registry_choose_gpu_budget_gate(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            auth, _j, _orig, _gk, _res = _make_multi_issue_family_fixture(root)
            reg = Registry(root / "models", auth, {})
            gpu_ver = reg.register(
                "vlm", "critic_v2", {"w": b"g"}, _critic_contract(gpu=True), "v0-gpu", "Apache-2.0", "base"
            )
            addr = {"rev": "r1", "page": 1}
            policy = {("operation", "critic_v2"): gpu_ver}
            base_budget = {
                "allow": [sha(addr)],
                "placement": "local",
                "online": True,
                "memory_mib": 256,
                "cpu_ms": 10,
                "usd8": 0,
            }
            with self.assertRaisesRegex(ValueError, "limit"):
                reg.choose(policy, "critic_v2", addr, base_budget)
            chosen, _ = reg.choose(policy, "critic_v2", addr, {**base_budget, "gpu_allowed": True})
            self.assertEqual(chosen["method"]["version"], gpu_ver.version)


class HolmBonferroniAndRolloutTests(unittest.TestCase):
    def _samples(self, *, n_fam: int = 250, tuned_wa: int = 0, regress_comma: bool = False) -> list[ClassEvalSample]:
        fams = {f"f{i}": 1 for i in range(n_fam)}
        out = []
        for cls in PROTECTED_ERROR_CLASSES:
            if cls == "wrong_address":
                out.append(ClassEvalSample(cls, 0, tuned_wa, n_fam, fams, b_only_errors=0, t_only_errors=tuned_wa))
            elif cls == "comma" and regress_comma:
                out.append(ClassEvalSample(cls, 5, 25, n_fam, fams, b_only_errors=1, t_only_errors=21))
            else:
                out.append(ClassEvalSample(cls, 10, 4, n_fam, fams, b_only_errors=7, t_only_errors=1))
        return out

    def test_holm_bonferroni_blocks_low_n_eff_regression_and_wrong_address(self) -> None:
        # Shadow exit blocked if n_eff < 200
        low = holm_bonferroni_gate(self._samples(n_fam=100))
        self.assertFalse(low.shadow_exit_allowed)
        self.assertFalse(low.admitted)

        # Regression caught by Holm-Bonferroni at FWER <= 0.05
        reg = holm_bonferroni_gate(self._samples(n_fam=250, regress_comma=True))
        self.assertTrue(reg.shadow_exit_allowed)
        self.assertFalse(reg.admitted)
        self.assertTrue(any("holm_regression:comma" in r for r in reg.blocking_reasons))

        # Hard zero tolerance on wrong_address
        wa = holm_bonferroni_gate(self._samples(n_fam=250, tuned_wa=1))
        self.assertFalse(wa.admitted)
        self.assertTrue(any("wrong_address_exceeded" in r for r in wa.blocking_reasons))

        # Clean improvement admitted
        good = holm_bonferroni_gate(self._samples(n_fam=250))
        self.assertTrue(good.shadow_exit_allowed)
        self.assertTrue(good.admitted)

        # Rollout state machine: shadow -> canary_5 -> canary_20 -> promoted -> rollback
        mgr = OffloadRolloutManager(candidate_sha="a" * 64, stable_sha="b" * 64)
        self.assertEqual(mgr.advance(good), "canary_5")
        self.assertEqual(mgr.advance(good), "canary_20")
        self.assertEqual(mgr.advance(good), "promoted")
        self.assertTrue(0 <= canary_bucket("fam_x") < 100)
        rb = mgr.verify_or_rollback("c" * 64)
        self.assertTrue(rb["rolled_back"])
        self.assertEqual(rb["active_sha"], "b" * 64)

    def test_rollout_manager_without_stable_sha_fails_closed_to_none(self) -> None:
        good = holm_bonferroni_gate(self._samples(n_fam=250))
        mgr = OffloadRolloutManager(candidate_sha="a" * 64)
        self.assertIsNone(mgr.stable_sha)
        self.assertIsNone(mgr.active_sha)
        self.assertIsNone(mgr.route_family("fam_any"))

        self.assertEqual(mgr.advance(good), "canary_5")
        self.assertIsNone(mgr.active_sha)
        routed = {mgr.route_family(f"fam_{i}") for i in range(100)}
        self.assertIn(None, routed)

        rb = mgr.verify_or_rollback("c" * 64)
        self.assertTrue(rb["rolled_back"])
        self.assertEqual(rb["stage"], "rolled_back")
        self.assertIsNone(rb["active_sha"])
        self.assertIsNone(mgr.active_sha)
        self.assertIsNone(mgr.route_family("fam_any"))

    def test_store_uses_scratch_without_tempfile(self) -> None:
        src = (ROOT / "tools/learning/store.py").read_text(encoding="utf-8")
        self.assertNotIn("import tempfile", src)
        self.assertNotIn("tempfile.", src)
        self.assertIn("from ops.scratch import Scratch", src)


if __name__ == "__main__":
    unittest.main()
