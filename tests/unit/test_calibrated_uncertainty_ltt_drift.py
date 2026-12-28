"""Unit & bwrap tests for calibrated uncertainty, Mondrian Cluster-LTT, GRC, and e-CUSUM."""

from __future__ import annotations

import json
import random
import shutil
import unittest
from decimal import Decimal
from pathlib import Path

import jsonschema
from PIL import Image, ImageDraw

from adapters.ocr.cascade.calibration import (
    CalibrationObservation,
    ClusterConformalRiskControl,
    ClusterLTT,
    ConformalCalibrator,
    MondrianCalibrator,
    cell_loss_decimal,
    min_families_for_crc,
    min_families_for_ltt,
    wsr_ucb,
)
from adapters.ocr.cascade.cascade import CascadePolicy, CascadeScheme
from adapters.ocr.cascade.drift import (
    DelayedLabelConfidenceSequence,
    FamilyECusumMonitor,
    FamilyProxyObservation,
)
from adapters.ocr.cascade.evidence import EvidenceBundle, crop_evidence_png
from adapters.ocr.cascade.grc import (
    build_grc_views,
    evaluate_grc_readings,
    plan_agent_grc_package,
    strip_verbalized_confidence,
)
from adapters.ocr.cascade.hybrid_runner import HybridCascadeExecutor
from adapters.ocr.cascade.post_calibration import BetaCalibrator, InductiveVennAbers, TreeEnsembleMetaScorer
from adapters.ocr.cascade.scoring import (
    META_FEATURE_NAMES,
    cell_confidence,
    extract_cell_features,
)
from adapters.ocr.engines.registry import EngineResult
from adapters.ocr.pipeline.document import extract_row_drift_features, track_schema_epoch_drift
from adapters.providers.billing import USD8Wallet
from ops.scratch import Scratch
from tools.eval.calibration_metrics import (
    adaptive_calibration_error,
    augrc,
    brier_decomposition,
    mce_at_tail,
    pre_calibration_power_check,
    smooth_ece,
    weighted_nll,
    worst_stratum_coverage_at_alpha,
)
from tools.learning import isolate
from tools.learning.calibrate import fit_and_certify_calibrator, group_kfold_by_family

ROOT = Path(__file__).resolve().parents[2]


def _cert_validator() -> jsonschema.Draft202012Validator:
    schema = json.loads((ROOT / "schemas/ocr/v1/calibration-certificate.json").read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema)


def _sample_img(text: str = "123,45") -> Image.Image:
    im = Image.new("RGB", (200, 80), "#FFFFFF")
    ImageDraw.Draw(im).text((20, 28), text, fill="#111827")
    return im


class CalibrationAndBoundsTests(unittest.TestCase):
    def test_zero_heuristic_weights_in_cascade_modules(self) -> None:
        for name in (
            "confidence.py",
            "scoring.py",
            "post_calibration.py",
            "calibration.py",
            "risk_bounds.py",
            "drift.py",
            "grc.py",
        ):
            src = (ROOT / "adapters/ocr/cascade" / name).read_text(encoding="utf-8")
            self.assertNotIn("0.6 * min", src, name)
            self.assertNotIn("base + 0.08", src, name)
            self.assertNotIn("base + 0.05", src, name)
            self.assertNotIn("1e-15", src, name)
            self.assertNotIn("0.45", src, name)
            self.assertNotIn("0.35", src, name)
            self.assertNotIn("0.55", src, name)

    def test_cluster_counterexample_10_families_fails_closed(self) -> None:
        obs: list[CalibrationObservation] = []
        # 9 clean families (100 cells each) + 1 completely corrupted family (100 cells).
        for fam in range(9):
            for _ in range(100):
                obs.append(CalibrationObservation(f"clean_{fam}", 0.96, Decimal("0.00")))
        for _ in range(100):
            obs.append(CalibrationObservation("bad_0", 0.96, Decimal("1.00")))

        # Naive cell-level CRC would falsely certify lambda < 1? No, 100/1000 = 10% here;
        # even with 10 clean-ish families, 10 < F_min (49 / 149) MUST fail closed!
        crc = ClusterConformalRiskControl.fit(obs, alpha=Decimal("0.02"))
        ltt = ClusterLTT.fit(obs, alpha=Decimal("0.02"))
        self.assertEqual(crc.threshold_lambda, Decimal("1.000000"))
        self.assertEqual(crc.status, "fail_closed")
        self.assertEqual(ltt.threshold_lambda, Decimal("1.000000"))
        self.assertEqual(ltt.status, "fail_closed")
        _cert_validator().validate(crc.to_dict())
        _cert_validator().validate(ltt.to_dict())

    def test_exact_f_min_power_thresholds_and_60_eval_families(self) -> None:
        self.assertEqual(min_families_for_crc(Decimal("0.02"), assumed_risk=Decimal("0.0")), 49)
        self.assertEqual(min_families_for_crc(Decimal("0.02"), assumed_risk=Decimal("0.01")), 98)
        self.assertEqual(min_families_for_ltt(Decimal("0.02"), delta=Decimal("0.05"), strata_count=1), 149)
        self.assertEqual(min_families_for_ltt(Decimal("0.02"), delta=Decimal("0.05"), strata_count=4), 217)
        self.assertEqual(min_families_for_ltt(Decimal("0.02"), delta=Decimal("0.05"), strata_count=8), 252)
        self.assertEqual(min_families_for_ltt(Decimal("0.005"), delta=Decimal("0.05"), strata_count=1), 598)
        self.assertEqual(min_families_for_ltt(Decimal("0.005"), delta=Decimal("0.05"), strata_count=4), 875)
        self.assertEqual(min_families_for_ltt(Decimal("0.005"), delta=Decimal("0.05"), strata_count=8), 1013)

        power_60 = pre_calibration_power_check(60, alpha=0.02, delta=0.05, strata_count=1)
        self.assertFalse(power_60["ltt_ready"])
        self.assertGreater(power_60["cp_ucb_at_zero_errors"], 0.048)
        self.assertLess(power_60["cp_ucb_at_zero_errors"], 0.050)

    def test_strict_gt_exact_decimal_loss_and_wsr(self) -> None:
        self.assertEqual(cell_loss_decimal("10,50", "10.50"), Decimal("0.00"))
        self.assertEqual(cell_loss_decimal("10,50", "10,51"), Decimal("1.00"))
        self.assertEqual(cell_loss_decimal("0", "", predicted_state="zero", truth_state="empty"), Decimal("1.00"))
        self.assertEqual(cell_loss_decimal(None, None, predicted_state="absent", truth_state="gap"), Decimal("1.00"))
        self.assertEqual(cell_loss_decimal("foo  bar", "foo bar", criticality="non_critical_text"), Decimal("0.05"))
        self.assertEqual(cell_loss_decimal("foo", "fob", criticality="non_critical_text"), Decimal("0.30"))
        self.assertEqual(cell_loss_decimal("10", "10", arithmetic_mismatch=True), Decimal("1.00"))

        cal = ConformalCalibrator.fit([(0.9, 0.0)] * 60, alpha=0.02)
        self.assertFalse(cal.should_accept(cal.threshold))
        self.assertTrue(cal.should_accept(min(1.0, cal.threshold + 0.05)))

        # WSR UCB at F=550 with non-zero empirical risk must stay strictly in [emp, 1].
        losses = [Decimal("1.00") if i % 100 == 0 else Decimal("0.00") for i in range(550)]
        emp = sum(losses, Decimal("0")) / Decimal(len(losses))
        u_wsr = wsr_ucb(losses, 0.05, Decimal("1.0"))
        self.assertGreaterEqual(u_wsr, emp)
        self.assertLessEqual(u_wsr, Decimal("1.000000"))

        # Exact ClusterLTT at 160 zero-error families certifies active lambda < 1.0 and validates schema.
        obs_160 = [
            CalibrationObservation(f"fam_{i}", 0.92 if i % 2 == 0 else 0.75, Decimal("0.00")) for i in range(160)
        ]
        cert = ClusterLTT.fit(obs_160, alpha=Decimal("0.02"), delta=Decimal("0.05"), min_coverage=Decimal("0.25"))
        self.assertEqual(cert.status, "active")
        self.assertLess(cert.threshold_lambda, Decimal("1.000000"))
        self.assertFalse(cert.should_accept(float(cert.threshold_lambda)))
        _cert_validator().validate(cert.to_dict())

        # Verifier change invalidates certificate immediately.
        revoked = cert.invalidate_for_verifier("f" * 64)
        self.assertEqual(revoked.status, "revoked")
        self.assertEqual(revoked.effective_lambda, Decimal("1.000000"))
        self.assertFalse(revoked.should_accept(0.9999))

    def test_mondrian_no_parent_fallback_and_selective_barrier(self) -> None:
        obs = [
            CalibrationObservation(f"t_{i}", 0.9, Decimal("0.00"), modality="pdf_scan", criticality="non_critical_text")
            for i in range(200)
        ] + [
            CalibrationObservation(f"n_{i}", 0.9, Decimal("0.00"), modality="pdf_scan", criticality="critical_numeric")
            for i in range(10)
        ]
        mondrian = MondrianCalibrator.fit(obs)
        crit_cert = mondrian.certificate_for(("pdf_scan", "critical_numeric"))
        self.assertEqual(crit_cert.status, "fail_closed")
        self.assertEqual(crit_cert.effective_lambda, Decimal("1.000000"))
        missing_cert = mondrian.certificate_for(("xlsx", "critical_numeric"))
        self.assertEqual(missing_cert.status, "fail_closed")
        self.assertEqual(missing_cert.effective_lambda, Decimal("1.000000"))

        # Non-monotonic selective risk: at high scores error rate is 100%, so LTT fails closed.
        bad_sel = [
            CalibrationObservation(f"m_{i}", 0.99, Decimal("1.00"))
            if i < 10
            else CalibrationObservation(f"m_{i}", 0.60, Decimal("0.00"))
            for i in range(200)
        ]
        cert_bad = ClusterLTT.fit(bad_sel, alpha=Decimal("0.02"), delta=Decimal("0.05"))
        self.assertEqual(cert_bad.status, "fail_closed")
        self.assertEqual(cert_bad.threshold_lambda, Decimal("1.000000"))


class ScoringDriftAndGrcTests(unittest.TestCase):
    def test_three_layer_scorer_veto_features_and_post_calibrators(self) -> None:
        self.assertEqual(len(META_FEATURE_NAMES), 25)
        gap_cell = {"state": "gap", "readings": {"prepared": {"text": "100"}}}
        cs_gap = cell_confidence(gap_cell, [99.0])
        self.assertTrue(cs_gap.veto_escalate)
        self.assertEqual(cs_gap.score, 0.0)

        feats = extract_cell_features(
            {"readings": {"a": {"text": "100,00"}, "b": {"text": "100,00"}}},
            [95.0, 90.0],
            critic_score=0.9,
            arithmetic_status="exact",
            balance_degree=2.0,
            drift_features={
                "table_schema_hamming_dist": 0.2,
                "col_width_drift_pct": 0.1,
                "page_boundary_row_flag": 1.0,
            },
        )
        self.assertEqual(set(feats.keys()), set(META_FEATURE_NAMES))
        self.assertAlmostEqual(feats["kish_agreement"], 0.5)
        self.assertEqual(feats["page_boundary_row_flag"], 1.0)

        # Beta & IVAP conservative p0
        scores = [i / 40.0 for i in range(41)]
        labels = [1 if i >= 20 else 0 for i in range(41)]
        beta = BetaCalibrator.fit(scores, labels)
        self.assertEqual(BetaCalibrator.from_dict(beta.to_dict()), beta)
        self.assertGreater(beta.predict(0.95), beta.predict(0.05))
        ivap = InductiveVennAbers.fit(scores, labels)
        p0, p1 = ivap.predict_bounds(0.9)
        self.assertLessEqual(p0, p1)
        self.assertEqual(ivap.predict(0.9), p0)
        self.assertEqual(InductiveVennAbers.from_dict(ivap.to_dict()), ivap)

    def test_document_exports_continuous_drift_features(self) -> None:
        rows = [
            ["1", "Alpha", "10,00"],
            ["2", "Beta", "20,00"],
            ["3", "Gamma", "30,00"],
            ["Total", ""],
        ]
        widths = [[20.0, 100.0, 40.0]] * 3 + [[120.0, 40.0]]
        rep = track_schema_epoch_drift(rows, baseline_rows=3, col_widths=widths, page_breaks=(3,))
        d = rep.features.to_dict()
        self.assertGreater(d["table_schema_hamming_dist"], 0.0)
        self.assertGreater(d["col_width_drift_pct"], 0.0)
        self.assertEqual(d["page_boundary_row_flag"], 1.0)
        per_row = extract_row_drift_features(rows, col_widths=widths, page_breaks=(3,))
        self.assertEqual(per_row[3]["page_boundary_row_flag"], 1.0)

    def test_grc_strips_verbalized_confidence_and_prereserves_k3(self) -> None:
        cleaned = strip_verbalized_confidence({"raw_lexeme": "42", "confidence": 0.99, "nested": {"prob": 0.99}})
        self.assertNotIn("confidence", cleaned)
        self.assertNotIn("prob", cleaned["nested"])

        img = _sample_img("123,45")
        self.assertEqual(len(build_grc_views(img, k=3)), 3)
        self.assertEqual(len(build_grc_views(img, k=5)), 5)
        with self.assertRaises(ValueError):
            build_grc_views(img, k=2)

        agree = evaluate_grc_readings(
            [
                {"raw_lexeme": "123,45", "confidence": 0.01},
                {"raw_lexeme": "123,45", "confidence": 0.99},
                {"raw_lexeme": "123,45", "confidence": 0.50},
            ]
        )
        self.assertTrue(agree.accepted)
        self.assertEqual(agree.grc_score, 1.0)
        self.assertFalse(agree.verbalized_confidence_used)

        disagree = evaluate_grc_readings(["123,45", "123,46", "123,45"])
        self.assertFalse(disagree.accepted)
        self.assertLess(disagree.mode_support_q, 1.0)

        p_reg = plan_agent_grc_package(
            "c1", arithmetic_mismatch=False, criticality="critical_numeric", unit_cost_usd8=10_000
        )
        self.assertEqual(
            (p_reg.mode, p_reg.view_count, p_reg.reserved_usd8, p_reg.max_retries), ("evpv_single", 1, 10_000, 0)
        )
        p_crit = plan_agent_grc_package(
            "c2", arithmetic_mismatch=True, criticality="critical_numeric", unit_cost_usd8=10_000
        )
        self.assertEqual(
            (p_crit.mode, p_crit.view_count, p_crit.reserved_usd8, p_crit.max_retries),
            ("grc_k3_prereserved", 3, 30_000, 0),
        )

        # HybridCascadeExecutor pre-reserves K=3 for critical arithmetic_mismatch (fails closed if wallet < 3x).
        png, size, _ = crop_evidence_png(img, (10, 10, 180, 70), dpi=300)
        recs = [
            {"kind": "region", "status": "OK", "gaps": []},
            {"kind": "word", "text": "25", "confidence": "98.0"},
            {
                "kind": "cell",
                "rows": [0, 1],
                "columns": [0, 1],
                "box": [10, 10, 180, 70],
                "readings": {"prepared": {"words": [2], "text": "25"}},
            },
        ]

        class _CountingAgent:
            def __init__(self) -> None:
                self.calls = 0

            def run_bundle(self, bundle, *, targets=("value",)):
                self.calls += 1
                return EngineResult(
                    "agy",
                    "m",
                    "OK",
                    observations=(
                        {
                            "answer": {
                                "slots": [
                                    {
                                        "slot_id": "AA",
                                        "visual_quality": "sharp",
                                        "cell_state": "value_present",
                                        "raw_lexeme": "24",
                                        "uncertainty_reason": "none",
                                        "decimal_check_str": "24",
                                        "confidence": 0.99,
                                    }
                                ]
                            }
                        },
                    ),
                    elapsed_ms=5,
                )

        small_wallet = USD8Wallet(25_000)  # < 3 * 10_000
        agent = _CountingAgent()
        ex_low = HybridCascadeExecutor(agents={"agy": agent}, wallet=small_wallet, default_call_cost_usd8=10_000)
        rep_low = ex_low.execute_page(
            recs,
            page_image=img,
            policy=CascadePolicy(scheme=CascadeScheme.CPU_HYBRID_AGENT, agent_grant=True),
            arithmetic_checks={0: "mismatch"},
        )
        self.assertEqual(agent.calls, 0)
        self.assertEqual(rep_low.decisions[0].reason, "usd8_budget_exceeded")

        ok_wallet = USD8Wallet(40_000)
        ex_ok = HybridCascadeExecutor(agents={"agy": agent}, wallet=ok_wallet, default_call_cost_usd8=10_000)
        rep_ok = ex_ok.execute_page(
            recs,
            page_image=img,
            policy=CascadePolicy(scheme=CascadeScheme.CPU_HYBRID_AGENT, agent_grant=True),
            arithmetic_checks={0: "mismatch"},
        )
        self.assertEqual(agent.calls, 3)
        self.assertEqual(rep_ok.escalations_sent, 3)
        self.assertEqual(rep_ok.attempts[0].grc["view_count"], 3)

        # GPU GRC helper ignores verbalized confidence.
        class _FakeGpu:
            def run(self, req):
                return EngineResult("vlm_gpu", "m", "OK", observations=({"text": "99,00", "confidence": 0.01},))

        bundle = EvidenceBundle.create(
            address={"page": 1, "source_sha": "a" * 64}, png_bytes=png, image_size=size, dpi=300
        )
        gpu_grc = ex_ok.execute_gpu_grc(bundle, gpu_engine=_FakeGpu(), k=3)
        self.assertTrue(gpu_grc.accepted)
        self.assertFalse(gpu_grc.verbalized_confidence_used)

    def test_ecusum_false_alarm_and_detection_delays(self) -> None:
        def _simulate(mu1: float, trials: int = 300) -> tuple[float, float | None]:
            rng = random.Random(20261224)  # noqa: S311  # deterministic test seed, non-crypto
            alarms = 0
            delays: list[int] = []
            for _ in range(trials):
                mon = FamilyECusumMonitor(
                    baselines={"z_arith": 0.01}, etas=(5.0, 15.0, 30.0), amber_threshold=20.0, red_threshold=200.0
                )
                hit = None
                for t in range(1, 201):
                    z = sum(1 for _ in range(100) if rng.random() < mu1) / 100.0
                    act = mon.observe(FamilyProxyObservation(f"fam_{t}", z_arith=z))
                    if act.stage == "red":
                        hit = t
                        break
                if hit is not None:
                    alarms += 1
                    delays.append(hit)
            return alarms / trials, (sum(delays) / len(delays) if delays else None)

        fa_rate, _ = _simulate(0.01, trials=400)
        self.assertLess(fa_rate, 0.015)  # ~0.7% on 400 trials with seed 20261224
        for mu1, lo, hi in ((0.02, 20.0, 42.0), (0.03, 10.0, 24.0), (0.05, 5.0, 15.0), (0.10, 3.0, 9.0)):
            rate, mean_d = _simulate(mu1, trials=200)
            self.assertGreater(rate, 0.98)
            assert mean_d is not None
            self.assertTrue(lo <= mean_d <= hi, f"mu1={mu1} delay={mean_d}")

        # Amber is strictly narrowing_only; Red forces fail-closed + epoch increment.
        mon = FamilyECusumMonitor(baselines={"z_arith": 0.01}, base_lambda=0.80)
        dup = mon.observe(FamilyProxyObservation("same", z_arith=0.0))
        self.assertFalse(dup.duplicate_family_ignored)
        dup2 = mon.observe(FamilyProxyObservation("same", z_arith=1.0))
        self.assertTrue(dup2.duplicate_family_ignored)
        for t in range(1, 5):
            act = mon.observe(FamilyProxyObservation(f"a_{t}", z_arith=0.10), weighted_crc_samples=[(0.50, 0.0, 1.0)])
            if act.stage == "amber":
                self.assertGreaterEqual(act.effective_lambda, 0.80)
            if act.stage == "red":
                self.assertEqual(act.effective_lambda, 1.0)
                self.assertTrue(act.increment_gate_epoch)
                break

        cs = DelayedLabelConfidenceSequence(alpha_target=0.02, delta=0.05)
        for _ in range(80):
            res = cs.observe(0.15)
        self.assertTrue(res["alarm"])


class CalibrationMetricsAndBwrapTests(unittest.TestCase):
    def test_calibration_metrics_and_brier_identity(self) -> None:
        scores = [0.95, 0.90, 0.88, 0.40, 0.30, 0.20] * 10
        labels = [1, 1, 1, 0, 0, 0] * 10
        fams = [f"f_{i // 6}" for i in range(60)]
        self.assertGreaterEqual(smooth_ece(scores, labels, family_ids=fams), 0.0)
        self.assertGreaterEqual(adaptive_calibration_error(scores, labels, family_ids=fams), 0.0)
        self.assertGreaterEqual(mce_at_tail(scores, labels, family_ids=fams), 0.0)
        brier = brier_decomposition(scores, labels, family_ids=fams)
        self.assertAlmostEqual(
            brier["brier_binned"], brier["reliability"] - brier["resolution"] + brier["uncertainty"], places=5
        )
        self.assertGreater(weighted_nll(scores, labels, family_ids=fams), 0.0)
        self.assertGreaterEqual(augrc(scores, [0.0 if y else 1.0 for y in labels], family_ids=fams), 0.0)
        ws = worst_stratum_coverage_at_alpha(
            [
                {"stratum": "s1", "family_id": fams[i], "score": scores[i], "loss": 0.0 if labels[i] else 1.0}
                for i in range(60)
            ]
        )
        self.assertEqual(ws["worst_stratum"], "s1")

    def test_bwrap_calibration_training_isolation_and_determinism(self) -> None:
        rows = []
        for f in range(12):
            for k in range(4):
                is_ok = 1 if (f + k) % 3 != 0 else 0
                rows.append(
                    {
                        "family_id": f"dev_{f:03d}",
                        "cohort": "development",
                        "modality": "pdf_scan",
                        "criticality": "critical_numeric",
                        "is_correct": is_ok,
                        "loss": "0.00" if is_ok else "1.00",
                        "features": {
                            name: (0.95 if is_ok else 0.30) if name == "word_conf_min" else 0.0
                            for name in META_FEATURE_NAMES
                        },
                    }
                )
        # GroupKFold zero leakage
        for tr, va in group_kfold_by_family(rows, n_splits=4):
            self.assertFalse({rows[i]["family_id"] for i in tr} & {rows[i]["family_id"] for i in va})

        # Cohort & Krippendorff guards
        with self.assertRaisesRegex(ValueError, "cohort_leak"):
            fit_and_certify_calibrator([{**rows[0], "cohort": "evaluation"}])
        with self.assertRaisesRegex(ValueError, "evaluation_family_overlap"):
            fit_and_certify_calibrator(rows, evaluation_family_ids=("dev_000",))
        with self.assertRaisesRegex(ValueError, "krippendorff_below_0_800"):
            fit_and_certify_calibrator(rows, krippendorff_alpha=0.75)

        # Bit-exact dual-run inside Contour A `bwrap` sandbox (RSS <= 256 MiB, schema-valid cert).
        if shutil.which("bwrap") is None:
            self.skipTest("bubblewrap not installed in this environment")
        with Scratch() as tmp:
            root = Path(tmp)
            ds = root / "ds"
            ds.mkdir()
            (ds / "manifest.json").write_text(
                json.dumps(
                    {
                        "processor": "confidence-calibration",
                        "krippendorff_alpha": "0.900",
                        "rows": rows,
                        "min_child_samples": 4,
                    }
                ),
                encoding="utf-8",
            )
            r1 = isolate.isolated(
                "train.py", "calibration", root / "out1", [(ds, "/data")], timeout=120, allow_system_python=True
            )
            isolate.isolated(
                "train.py", "calibration", root / "out2", [(ds, "/data")], timeout=120, allow_system_python=True
            )
            self.assertLessEqual(r1["peak_kib"], 256 * 1024)
            sha1 = (root / "out1/artifact.sha256").read_text(encoding="utf-8").strip()
            sha2 = (root / "out2/artifact.sha256").read_text(encoding="utf-8").strip()
            self.assertEqual(sha1, sha2)
            scorer = TreeEnsembleMetaScorer.from_dict(
                json.loads((root / "out1/meta_scorer.json").read_text(encoding="utf-8"))
            )
            self.assertGreater(scorer.predict_proba({"word_conf_min": 0.99}), 0.0)
            certs = json.loads((root / "out1/certificates.json").read_text(encoding="utf-8"))
            self.assertTrue(certs)
            for c in certs:
                _cert_validator().validate(c)


if __name__ == "__main__":
    unittest.main()
