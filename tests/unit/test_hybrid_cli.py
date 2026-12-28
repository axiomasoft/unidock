"""Tests for direct AGY/Codex CLI adapters, HybridCascadeExecutor, and offloading."""

from __future__ import annotations

import stat
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from adapters.ocr.cascade.cascade import CascadePolicy, CascadeScheme
from adapters.ocr.cascade.evidence import EvidenceBundle, crop_evidence_png
from adapters.ocr.cascade.hybrid_runner import HybridCascadeExecutor
from adapters.providers.transports.cli_live import AgyDirectAdapter, CodexDirectAdapter, DirectCliConfig
from ops.scratch import Scratch
from tools.learning.offload import measure_cascade_offloading


def _make_fake_cli(folder: Path, name: str, script_body: str) -> Path:
    path = folder / name
    path.write_text("#!/usr/bin/env python3\n" + script_body, encoding="utf-8")
    path.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return path


def _make_bundle() -> EvidenceBundle:
    img = Image.new("RGB", (200, 100), "white")
    draw = ImageDraw.Draw(img)
    draw.text((20, 30), "123,45", fill="black")
    png, size, _ = crop_evidence_png(img, (10, 10, 120, 60), dpi=300)
    return EvidenceBundle.create(
        address={"page": 1, "row": 1},
        png_bytes=png,
        image_size=size,
        dpi=300,
        header="Сумма, руб.",
        footnotes=("в т.ч. НДС 20%",),
        candidates=("123.45", "12345"),
    )


class HybridCliTests(unittest.TestCase):
    def test_disabled_by_default_fails_closed(self) -> None:
        bundle = _make_bundle()
        agy = AgyDirectAdapter(DirectCliConfig())
        codex = CodexDirectAdapter(DirectCliConfig())
        self.assertEqual(agy.run_bundle(bundle).status, "DISABLED")
        self.assertEqual(codex.run_bundle(bundle).status, "DISABLED")

    def test_agy_and_codex_direct_execution_and_quota(self) -> None:
        bundle = _make_bundle()
        with Scratch() as tmp:
            root = Path(tmp)
            fake_agy = _make_fake_cli(
                root,
                "fake_agy",
                """
import json, sys
print(json.dumps({"status": "SUCCESS", "structured_output": {"value": "123,45"}}))
""",
            )
            fake_codex = _make_fake_cli(
                root,
                "fake_codex",
                """
import json, sys
args = sys.argv[1:]
out_path = args[args.index("-o") + 1]
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump({"value": "123,45"}, fh)
print(json.dumps({"type": "turn.completed"}))
""",
            )
            agy = AgyDirectAdapter(
                DirectCliConfig(
                    agy_enabled=True,
                    model="neon-test",
                    binary_path=str(fake_agy),
                    max_calls_per_run=1,
                    memory_limit_mb=0,
                )
            )
            res = agy.run_bundle(bundle)
            self.assertEqual(res.status, "OK")
            self.assertEqual(res.observations[0]["answer"], {"value": "123,45"})
            self.assertEqual(res.observations[0]["unit"], "launch")
            self.assertEqual(agy.run_bundle(bundle).status, "QUOTA_EXCEEDED")

            codex = CodexDirectAdapter(
                DirectCliConfig(
                    codex_enabled=True,
                    model="codex-test",
                    binary_path=str(fake_codex),
                    max_calls_per_run=2,
                    memory_limit_mb=0,
                )
            )
            res2 = codex.run_bundle(bundle)
            self.assertEqual(res2.status, "OK")
            self.assertEqual(res2.observations[0]["answer"], {"value": "123,45"})

    def test_timeout_and_invalid_json_are_isolated(self) -> None:
        bundle = _make_bundle()
        with Scratch() as tmp:
            root = Path(tmp)
            slow = _make_fake_cli(
                root,
                "slow_agy",
                "import time; time.sleep(5)\n",
            )
            bad = _make_fake_cli(
                root,
                "bad_agy",
                "print('not json')\n",
            )
            t_res = AgyDirectAdapter(
                DirectCliConfig(
                    agy_enabled=True,
                    model="m",
                    binary_path=str(slow),
                    timeout_s=0.2,
                    memory_limit_mb=0,
                )
            ).run_bundle(bundle)
            self.assertEqual(t_res.status, "TIMEOUT")
            self.assertIn("agy_timeout", t_res.gaps)

            b_res = AgyDirectAdapter(
                DirectCliConfig(
                    agy_enabled=True,
                    model="m",
                    binary_path=str(bad),
                    memory_limit_mb=0,
                )
            ).run_bundle(bundle)
            self.assertEqual(b_res.status, "INVALID_OUTPUT")

    def test_hybrid_executor_and_gradual_offloading(self) -> None:
        img = Image.new("RGB", (300, 160), "white")
        records = [
            {
                "kind": "word",
                "id": "w0",
                "text": "100,00",
                "confidence": 99.0,
            },
            {
                "kind": "word",
                "id": "w1",
                "text": "200,00",
                "confidence": 40.0,
            },
            {
                "kind": "cell",
                "box": [10, 10, 100, 50],
                "rows": [0, 1],
                "columns": [0, 1],
                "confidence": 0.99,
                "readings": {"best": {"text": "100,00", "words": [1]}},
                "layer": "ocr",
            },
            {
                "kind": "cell",
                "box": [110, 10, 220, 50],
                "rows": [0, 1],
                "columns": [1, 2],
                "confidence": 0.40,
                "readings": {"best": {"text": "200,00", "words": [2]}, "control": {"text": "20,00"}},
                "layer": "ocr",
            },
        ]
        with Scratch() as tmp:
            fake_agy = _make_fake_cli(
                Path(tmp),
                "agy_ok",
                'import json; print(json.dumps({"status":"SUCCESS","structured_output":{"slots":[{"slot_id":"AA","visual_quality":"sharp","cell_state":"value_present","raw_lexeme":"200,00","uncertainty_reason":"none","decimal_check_str":"200.00"}]}}))\n',
            )
            agy = AgyDirectAdapter(
                DirectCliConfig(
                    agy_enabled=True,
                    model="neon-test",
                    binary_path=str(fake_agy),
                    memory_limit_mb=0,
                )
            )
            executor = HybridCascadeExecutor(agents={"agy": agy})
            policy = CascadePolicy(
                scheme=CascadeScheme.CPU_HYBRID_AGENT,
                threshold=0.85,
                agent_grant=True,
                preferred_agent="agy",
            )
            base_report = executor.execute_page(
                records,
                page_image=img,
                policy=policy,
                address_base={"source_sha": "a" * 64, "page": 1},
                critic_scores={0: 0.99, 1: 0.40},
            )
            self.assertEqual(base_report.escalations_sent, 1)
            self.assertEqual(base_report.escalations_resolved, 1)

            # After local neural tuning, both cells clear the threshold with 0 escalations.
            tuned_records = [
                {"kind": "word", "id": "w0", "text": "100,00", "confidence": 99.0},
                {"kind": "word", "id": "w1", "text": "200,00", "confidence": 98.0},
                dict(records[2], confidence=0.99, readings={"best": {"text": "100,00", "words": [1]}}),
                dict(records[3], confidence=0.98, readings={"best": {"text": "200,00", "words": [2]}}),
            ]
            tuned_report = executor.execute_page(
                tuned_records,
                page_image=img,
                policy=policy,
                address_base={"source_sha": "a" * 64, "page": 1},
                critic_scores={0: 0.99, 1: 0.98},
            )
            self.assertEqual(tuned_report.escalations_sent, 0)
            offload = measure_cascade_offloading(
                [base_report],
                [tuned_report],
                baseline_correct=2,
                tuned_correct=2,
            )
            self.assertTrue(offload["admitted"])
            self.assertGreater(offload["offload_reduction_pp"], 0.0)

    def test_multi_target_packet_and_unsafe_extra_args_rejected(self) -> None:
        bundle = _make_bundle()
        with Scratch() as tmp:
            root = Path(tmp)
            fake_codex = _make_fake_cli(
                root,
                "multi_codex",
                """
import json, sys
args = sys.argv[1:]
out_path = args[args.index("-o") + 1]
task = json.loads(sys.stdin.read())
targets = json.loads(task["instruction"])["targets"]
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump({k: "1" for k in targets}, fh)
print(json.dumps({"type": "turn.completed"}))
""",
            )
            codex = CodexDirectAdapter(
                DirectCliConfig(
                    codex_enabled=True,
                    model="codex-test",
                    binary_path=str(fake_codex),
                    memory_limit_mb=0,
                )
            )
            res = codex.run_bundle(bundle, targets=("qty", "price"))
            self.assertEqual(res.status, "OK")
            self.assertEqual(res.observations[0]["answer"], {"qty": "1", "price": "1"})
            self.assertEqual(res.confidence, 0.0)

            unsafe = AgyDirectAdapter(
                DirectCliConfig(
                    agy_enabled=True,
                    model="m",
                    binary_path=str(fake_codex),
                    extra_args=("--sandbox=off",),
                    memory_limit_mb=0,
                )
            )
            u_res = unsafe.run_bundle(bundle)
            self.assertEqual(u_res.status, "DISABLED")
            self.assertIn("unsafe_extra_args", u_res.gaps)

    def test_model_identity_verification_and_auth_home_validation(self) -> None:
        bundle = _make_bundle()
        with Scratch() as tmp:
            root = Path(tmp)
            reported_match = _make_fake_cli(
                root,
                "agy_match",
                'import json; print(json.dumps({"status":"SUCCESS","model":"gemini-helium-low","structured_output":{"value":"123,45"}}))\n',
            )
            reported_wrong = _make_fake_cli(
                root,
                "agy_wrong",
                'import json; print(json.dumps({"status":"SUCCESS","model":"other-model","structured_output":{"value":"123,45"}}))\n',
            )
            reported_none = _make_fake_cli(
                root,
                "agy_none",
                'import json; print(json.dumps({"status":"SUCCESS","structured_output":{"value":"123,45"}}))\n',
            )
            ok = AgyDirectAdapter(
                DirectCliConfig(
                    agy_enabled=True,
                    model="gemini-helium-low",
                    binary_path=str(reported_match),
                    memory_limit_mb=0,
                    require_reported_model=True,
                )
            ).run_bundle(bundle)
            self.assertEqual(ok.status, "OK")
            self.assertTrue(ok.observations[0]["model_verified"])
            self.assertEqual(ok.observations[0]["model_identity_source"], "reported")
            self.assertEqual(ok.observations[0]["max_retries"], 0)

            mismatch = AgyDirectAdapter(
                DirectCliConfig(
                    agy_enabled=True,
                    model="gemini-helium-low",
                    binary_path=str(reported_wrong),
                    memory_limit_mb=0,
                )
            ).run_bundle(bundle)
            self.assertEqual(mismatch.status, "MODEL_MISMATCH")
            self.assertIn("model_identity_mismatch", mismatch.gaps)

            unverified = AgyDirectAdapter(
                DirectCliConfig(
                    agy_enabled=True,
                    model="gemini-helium-low",
                    binary_path=str(reported_none),
                    memory_limit_mb=0,
                    require_reported_model=True,
                )
            ).run_bundle(bundle)
            self.assertEqual(unverified.status, "MODEL_UNVERIFIED")
            self.assertIn("model_identity_unreported", unverified.gaps)

            # Relative/symlink auth_home rejected fail-closed.
            rel_cfg = DirectCliConfig(agy_enabled=True, model="m", auth_home="relative/dir")
            self.assertEqual(AgyDirectAdapter(rel_cfg).run_bundle(bundle).status, "DISABLED")
            link = root / "home_link"
            link.symlink_to(root)
            link_cfg = DirectCliConfig(agy_enabled=True, model="m", auth_home=str(link))
            self.assertEqual(AgyDirectAdapter(link_cfg).run_bundle(bundle).status, "DISABLED")

    def test_json_schema_mode_and_provider_factory(self) -> None:
        from adapters.providers.transports.cli_live import build_cli_adapter

        bundle = _make_bundle()
        schema_path = Path(__file__).resolve().parents[2] / "schemas/eval/v1/visual-page.json"
        valid_page = {
            "blocks": [
                {
                    "role": "title",
                    "bbox_norm": [0.1, 0.1, 0.9, 0.2],
                    "text": "Test Heading",
                    "criticality": "normal",
                }
            ]
        }
        with Scratch() as tmp:
            root = Path(tmp)
            fake_agy = _make_fake_cli(
                root,
                "agy_schema",
                f'import json, sys\nassert "--model" not in sys.argv\nprint(json.dumps({{"status":"SUCCESS","structured_output":{valid_page!r}}}))\n',
            )
            fake_agy_bad = _make_fake_cli(
                root,
                "agy_schema_bad",
                'import json; print(json.dumps({"status":"SUCCESS","structured_output":{"wrong":1}}))\n',
            )
            fake_codex = _make_fake_cli(
                root,
                "codex_schema",
                f'import json, sys\nout=sys.argv[sys.argv.index("-o")+1]\nopen(out,"w").write(json.dumps({valid_page!r}))\nprint(json.dumps({{"type":"turn.completed"}}))\n',
            )
            agy = build_cli_adapter(
                "agy",
                DirectCliConfig(
                    agy_enabled=True,
                    model="default",
                    binary_path=str(fake_agy),
                    memory_limit_mb=0,
                ),
            )
            res_agy = agy.run_bundle(
                bundle,
                response_mode="json_schema",
                schema_path=schema_path,
                prompt_override="Extract all visible blocks.",
            )
            self.assertEqual(res_agy.status, "OK")
            self.assertEqual(res_agy.observations[0]["answer"], valid_page)

            bad = build_cli_adapter(
                "agy",
                DirectCliConfig(
                    agy_enabled=True,
                    model="default",
                    binary_path=str(fake_agy_bad),
                    memory_limit_mb=0,
                ),
            ).run_bundle(bundle, response_mode="json_schema", schema_path=schema_path)
            self.assertEqual(bad.status, "INVALID_OUTPUT")

            codex = build_cli_adapter(
                "codex",
                DirectCliConfig(
                    codex_enabled=True,
                    model="default",
                    binary_path=str(fake_codex),
                    memory_limit_mb=0,
                ),
            )
            res_codex = codex.run_bundle(
                bundle,
                response_mode="json_schema",
                schema_path=schema_path,
                prompt_override="Extract all visible blocks.",
            )
            self.assertEqual(res_codex.status, "OK")
            self.assertEqual(res_codex.observations[0]["answer"], valid_page)

            with self.assertRaisesRegex(ValueError, "unsupported_cli_provider"):
                build_cli_adapter("unknown", DirectCliConfig())


if __name__ == "__main__":
    unittest.main()
