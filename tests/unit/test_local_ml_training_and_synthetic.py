"""Unit tests for 2-contour training, Readiness Gate, synthetic generator, and Domain Gap Gate."""

from __future__ import annotations

import hashlib
import json
import unittest
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw

from adapters.wire import sha
from ops.scratch import Scratch
from tools.learning import isolate, repro, train
from tools.learning.domain_gap import (
    compute_c2st_auroc,
    compute_polynomial_kid,
    compute_rbf_mmd,
    evaluate_domain_gap_gate,
)
from tools.learning.readiness import (
    build_replay_buffer,
    compute_kish_deff,
    evaluate_canary_non_forgetting,
    evaluate_readiness,
    l2_sp_gradient,
    l2_sp_penalty,
    split_by_family_id,
)
from tools.learning.synthetic import (
    REQUIRED_ALPHABET,
    SyntheticCellGenerator,
    clamp_ink_bleed_intensity,
    discover_safe_fonts,
    verify_font_alphabet,
)


def _write_synthetic_dataset(root: Path, processor: str = "multitask-critic-v2") -> Path:
    ds = root / "ds"
    ds.mkdir(parents=True, exist_ok=True)
    rows = []
    for i in range(6):
        im = Image.new("RGB", (192, 48), "white")
        draw = ImageDraw.Draw(im)
        if i % 2 == 0:
            draw.line((10, 24, 180, 24), fill="red", width=3)
        fname = f"c{i}.png"
        fpath = ds / fname
        im.save(fpath, format="PNG")
        digest = sha(fpath.read_bytes())
        rows.append(
            {
                "issue": f"i{i}",
                "file": fname,
                "split": "train",
                "family_id": f"fam_{i}",
                "cohort": "synthetic",
                "target": {"crop_sha": digest},
                "label": "12,34" if i % 2 == 0 else "1234",
                "is_error": i % 2 == 0,
                "ctc_stats": {
                    "min_margin": 0.15 if i % 2 == 0 else 0.9,
                    "mean_confidence": 0.55 if i % 2 == 0 else 0.96,
                },
                "defects": {"stamp_occlusion": 1 if i % 2 == 0 else 0},
            }
        )
    (ds / "manifest.json").write_text(
        json.dumps({"v": 1, "purpose": "general", "processor": processor, "rows": rows}),
        encoding="utf-8",
    )
    return ds


def _make_dummy_wheel(path: Path, *, license_str: str = "MIT", include_pth: bool = False) -> str:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("demo_pkg-1.0.0.dist-info/METADATA", f"Name: demo-pkg\nVersion: 1.0.0\nLicense: {license_str}\n")
        zf.writestr("demo_pkg/__init__.py", "VERSION = '1.0.0'\n")
        if include_pth:
            zf.writestr("evil_hook.pth", "import os\n")
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TwoContourTrainingTests(unittest.TestCase):
    def test_contour_a_bit_exact_sha256_and_legacy_removed(self) -> None:
        src = (Path(__file__).resolve().parents[2] / "tools/learning/train.py").read_text(encoding="utf-8")
        self.assertNotIn("lstmtraining", src)
        self.assertNotIn("tensorflow", src)
        self.assertNotIn("keras", src)

        with Scratch() as tmp:
            root = Path(tmp)
            ds = _write_synthetic_dataset(root)
            out1, out2 = root / "out1", root / "out2"
            m1 = train.train_critic_v2_contour_a(ds, out1, epochs=6)
            m2 = train.train_critic_v2_contour_a(ds, out2, epochs=6)
            self.assertEqual(m1["weights_sha256"], m2["weights_sha256"])
            self.assertEqual(
                (out1 / "critic_v2.weights.bin").read_bytes(), (out2 / "critic_v2.weights.bin").read_bytes()
            )

    def test_contour_b_gpu_command_fresh_lora_and_dual_run(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            ds = _write_synthetic_dataset(root, processor="pp-ocrv6-lora")
            cmd = isolate.build_contour_b_gpu_command(root / "base", ds, root / "out", rank=8)
            self.assertIn("--network=none", cmd)
            self.assertIn("--device=nvidia.com/gpu=all", cmd)
            self.assertIn("CUBLAS_WORKSPACE_CONFIG=:4096:8", cmd)
            self.assertIn("CUDNN_DETERMINISTIC=1", cmd)
            self.assertIn("CTC_BACKWARD_DEVICE=cpu", cmd)

            with self.assertRaisesRegex(ValueError, "lora_on_lora_forbidden"):
                isolate.build_contour_b_gpu_command(root / "base", ds, root / "out", parent_lineage="lora-prev-run")
            with self.assertRaisesRegex(ValueError, "lora_on_lora_forbidden"):
                train.train_l1_lora_contour_b(ds, root / "out_bad", parent_lineage="lora-v1")
            with self.assertRaisesRegex(ValueError, "dual_run_cer_drift"):
                train.train_l1_lora_contour_b(ds, root / "out_drift", dual_run_cer_override=(0.020, 0.025))

            prov = train.train_l1_lora_contour_b(ds, root / "out_ok", rank=16, dual_run_cer_override=(0.0200, 0.0205))
            self.assertTrue(prov["bit_exact_match"])
            self.assertLessEqual(prov["delta_cer_dev"], 0.001)

    def test_readiness_gate_replay_split_l2_sp_and_canary(self) -> None:
        kish = compute_kish_deff({"f1": 50, "f2": 10}, m_max=20)
        self.assertEqual(kish.n_capped, 30)
        self.assertGreater(kish.kish_deff, 1.0)

        rows = [{"family_id": f"f{i // 10}", "cohort": "development"} for i in range(300)]
        ready_critic = evaluate_readiness("critic_v2", rows, synthetic_count=5000)
        self.assertTrue(ready_critic.ready, ready_critic.reasons)
        not_ready_syn = evaluate_readiness("critic_v2", rows, synthetic_count=100)
        self.assertFalse(not_ready_syn.ready)

        tr, va = split_by_family_id(rows, train_ratio=0.8)
        self.assertFalse({r["family_id"] for r in tr} & {r["family_id"] for r in va})

        syn_rows = [{"family_id": f"s{i}", "cohort": "synthetic"} for i in range(500)]
        buf, stats = build_replay_buffer(syn_rows, rows, synthetic_ratio=0.75, m_max=20)
        self.assertTrue(0.70 <= stats["synthetic_ratio"] <= 0.80)
        self.assertEqual(len(buf), stats["total"])

        pen = l2_sp_penalty([1.0, 2.0], [1.0, 0.0], alpha=0.5)
        self.assertAlmostEqual(pen, 1.0)
        self.assertEqual(l2_sp_gradient([1.0, 2.0], [1.0, 0.0], alpha=0.5), [0.0, 1.0])

        self.assertTrue(evaluate_canary_non_forgetting(0.030, 0.031, canary_lines=200).passed)
        self.assertFalse(evaluate_canary_non_forgetting(0.030, 0.033, canary_lines=200).passed)
        self.assertFalse(evaluate_canary_non_forgetting(0.030, 0.030, canary_lines=100).passed)


class SyntheticAndDomainGapTests(unittest.TestCase):
    def test_font_alphabet_ci_and_osifont_rejection(self) -> None:
        bad_osi = verify_font_alphabet("/usr/share/fonts/osifont.ttf")
        self.assertFalse(bad_osi.passed)
        self.assertIn("osifont", bad_osi.forbidden_reason or "")

        safe = discover_safe_fonts(limit=3)
        self.assertTrue(safe, "Expected at least one host font covering required Cyrillic+symbol alphabet")
        rep = verify_font_alphabet(safe[0])
        self.assertTrue(rep.passed, rep)
        self.assertEqual(rep.missing_chars, "")
        self.assertIn("∅", REQUIRED_ALPHABET)

    def test_synthetic_generator_domain_neutral_and_ink_bleed(self) -> None:
        self.assertAlmostEqual(clamp_ink_bleed_intensity(0.2), 0.2)
        with self.assertRaisesRegex(ValueError, "ink_bleed_out_of_range"):
            clamp_ink_bleed_intensity(0.5)

        gen = SyntheticCellGenerator(lexicon_provider=lambda: ("EXT_TOKEN_1",))
        samples = gen.generate(12)
        self.assertEqual(len(samples), 12)
        for s in samples:
            self.assertEqual(s.cohort, "synthetic")
            self.assertEqual(s.image.size, (192, 48))
            self.assertTrue(0.1 <= s.ink_bleed <= 0.3)

    def test_domain_gap_gate_pass_fail_and_cohort_guard(self) -> None:
        syn_imgs = [Image.new("RGB", (192, 48), (245, 245, 245)) for _ in range(10)]
        real_same = [Image.new("RGB", (192, 48), (245, 245, 245)) for _ in range(10)]
        real_shift = [Image.new("RGB", (192, 48), (15, 15, 180)) for _ in range(10)]
        origins = [{"family": f"d{i}", "cohort": "development"} for i in range(10)]

        rep_pass = evaluate_domain_gap_gate(syn_imgs, real_same, origins)
        self.assertEqual(rep_pass.status, "PASS")
        self.assertTrue(rep_pass.passed)
        self.assertLess(rep_pass.c2st_auroc, 0.75)

        rep_fail = evaluate_domain_gap_gate(syn_imgs, real_shift, origins)
        self.assertEqual(rep_fail.status, "FAIL")
        self.assertFalse(rep_fail.passed)
        self.assertGreater(rep_fail.c2st_auroc, 0.95)

        self.assertGreater(compute_rbf_mmd([[0.0, 0.0], [0.1, 0.1]], [[5.0, 5.0], [5.1, 5.1]]), 0.0)
        self.assertGreater(compute_polynomial_kid([[0.0, 0.0], [0.1, 0.1]], [[5.0, 5.0], [5.1, 5.1]]), 0.0)
        self.assertGreater(compute_c2st_auroc([[0.0, 0.0]] * 6, [[5.0, 5.0]] * 6), 0.9)

        with self.assertRaisesRegex(ValueError, "cohort_leak"):
            evaluate_domain_gap_gate(syn_imgs, real_same, [{"family": "x", "cohort": "evaluation"}])

    def test_wheel_supply_chain_auditor(self) -> None:
        with Scratch() as tmp:
            wdir = Path(tmp)
            good_whl = wdir / "good-1.0.0-py3-none-any.whl"
            good_sha = _make_dummy_wheel(good_whl, license_str="MIT")
            ok = repro.audit_learning_wheels(wdir, expected_hashes={good_whl.name: good_sha})
            self.assertTrue(ok["passed"], ok)

            pth_whl = wdir / "pth-1.0.0-py3-none-any.whl"
            pth_sha = _make_dummy_wheel(pth_whl, license_str="MIT", include_pth=True)
            bad = repro.audit_learning_wheels(wdir, expected_hashes={good_whl.name: good_sha, pth_whl.name: pth_sha})
            self.assertFalse(bad["passed"])

            agpl_whl = wdir / "copyleft-1.0.0-py3-none-any.whl"
            agpl_sha = _make_dummy_wheel(agpl_whl, license_str="AGPL-3.0")
            bad_lic = repro.audit_learning_wheels(
                wdir,
                expected_hashes={good_whl.name: good_sha, pth_whl.name: pth_sha, agpl_whl.name: agpl_sha},
            )
            self.assertFalse(bad_lic["passed"])

    def test_synthetic_train_leak_guard_and_cascade_calibration(self) -> None:
        from tools.eval.snapshots import load_archive, reserved_families
        from tools.learning.synthetic_train import (
            assert_disjoint_from_validation,
            build_synthetic_tsr_dataset,
            calibrate_cascade_threshold,
        )

        val_snaps = load_archive(Path("corpus/snapshots"), recursive=True)
        val_fams = sorted(reserved_families(val_snaps))
        self.assertGreaterEqual(len(val_fams), 66)
        with self.assertRaisesRegex(ValueError, "validation_family_leak"):
            assert_disjoint_from_validation([val_fams[0], "syn_safe_0"])
        ok = assert_disjoint_from_validation(["syn_safe_0", "syn_safe_1"])
        self.assertEqual(ok["overlap"], 0)

        with Scratch() as tmp:
            ds = Path(tmp) / "tsr_ds"
            man = build_synthetic_tsr_dataset(ds, sample_count=60, n_families=6)
            self.assertEqual(man["sample_count"], 60)
            self.assertEqual(man["leak_check"]["overlap"], 0)

        cal = calibrate_cascade_threshold([0.92, 0.90, 0.88, 0.40, 0.30, 0.25], [0, 0, 0, 1, 1, 1])
        self.assertTrue(cal["target_met"])
        self.assertLessEqual(cal["clean_escalation_rate"], 0.05)
        self.assertEqual(cal["error_recall"], 1.0)

    def test_realistic_single_voice_synthetic_critic_dataset(self) -> None:
        from tools.learning.dev_cohort import generate_synthetic_crops
        from tools.learning.synthetic_train import build_synthetic_critic_dataset

        with Scratch() as tmp:
            root = Path(tmp)
            syn = root / "syn"
            ds = root / "ds"
            generate_synthetic_crops(syn, count=60, seed=11)
            man, _val = build_synthetic_critic_dataset(syn, ds, train_families=4, seed=11)
            rows = man["rows"]
            clean_single = [r for r in rows if r["is_error"] == 0 and r["y2"] == ""]
            err_rows = [r for r in rows if r["is_error"] == 1]
            self.assertTrue(clean_single or len(err_rows) == len(rows))
            for r in rows:
                cs = r["ctc_stats"]
                self.assertIn("mean_confidence", cs)
                self.assertIn("min_margin", cs)
                self.assertIn("mean_entropy", cs)
                self.assertTrue(0.0 <= cs["min_margin"] <= 1.0)


if __name__ == "__main__":
    unittest.main()
